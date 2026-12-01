"""What a unit (or a whole run) cost: peak memory, CPU seconds and wall time (ADR-012 §1).

Standard library only (ADR-009): memory comes from /proc on Linux, from the Win32 process counters on
Windows, and from getrusage elsewhere. A background thread samples resident memory every
`internal.resources.sample_interval`; the OS peak counter catches spikes between samples whenever the
process peak rises during the measured window. Units run one at a time within a process, so a unit's
figures are its own (child-stream fan-out inside a unit counts towards that unit).
"""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

MIB = 1024 * 1024  # due: allow-literal — bytes per MiB (unit conversion, not a tunable)
SECONDS_DIGITS = 2  # due: allow-literal — reporting precision of cpu_s / wall_s, not behaviour


if sys.platform == "win32":  # one definition per platform, so mypy checks each against its own stubs

    def _os_memory() -> tuple[int | None, int | None]:
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = Counters()
        counters.cb = ctypes.sizeof(Counters)
        kernel32 = ctypes.WinDLL("kernel32")
        psapi = ctypes.WinDLL("psapi")
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE  # a pseudo-handle: keep every bit
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
        if not psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            return None, None
        return int(counters.WorkingSetSize), int(counters.PeakWorkingSetSize)

else:

    def _os_memory() -> tuple[int | None, int | None]:
        import resource

        peak_raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        peak = peak_raw if sys.platform == "darwin" else peak_raw * 1024  # due: allow-literal — KiB on Linux
        current = None
        if sys.platform.startswith("linux"):
            with Path("/proc/self/statm").open(encoding="ascii") as fh:
                current = int(fh.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
        return current, peak


def memory() -> tuple[int | None, int | None]:
    """(current resident bytes, peak resident bytes) of this process; None where the OS can't say."""
    try:
        return _os_memory()
    except (OSError, ValueError, ImportError, AttributeError):
        return None, None


class SharedCpu:
    """Splits the process's CPU time fairly between units that run at the same time (ADR-012 §3).

    One process runs several units concurrently (asyncio), so `time.process_time()` can't be read per
    unit. Every interval between two events (a unit joining or leaving, a snapshot) is divided equally
    among the units active during it, which is exact for the piecewise-constant number of units.
    It also records the most units that ran alongside each one (`parallel`).
    """

    def __init__(self, clock: Any = time.process_time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._last = clock()
        self._cpu: dict[object, float] = {}
        self._parallel: dict[object, int] = {}

    def _tick(self) -> None:
        now = self._clock()
        if self._cpu:
            share = (now - self._last) / len(self._cpu)
            for key in self._cpu:
                self._cpu[key] += share
        self._last = now

    def join(self, key: object) -> None:
        with self._lock:
            self._tick()
            self._cpu[key] = 0.0
            for other in self._cpu:
                self._parallel[other] = max(self._parallel.get(other, 1), len(self._cpu))

    def current(self, key: object) -> tuple[float, int]:
        with self._lock:
            self._tick()
            return self._cpu.get(key, 0.0), self._parallel.get(key, 1)

    def leave(self, key: object) -> tuple[float, int]:
        with self._lock:
            self._tick()
            return self._cpu.pop(key, 0.0), self._parallel.pop(key, 1)

    def active(self) -> int:
        with self._lock:
            return len(self._cpu)


class CostMeter:
    """Start it before the work, read `snapshot()` (or `stop()`) after. Thread-safe and cheap."""

    def __init__(self, interval_s: float, share: SharedCpu | None = None) -> None:
        """With `share`, CPU is this unit's fair share and `parallel` is reported (concurrent units)."""
        self.interval_s = interval_s
        self._share = share
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._max = 0
        self._peak_before: int | None = None
        self._cpu0 = self._wall0 = 0.0
        self._stopped = False

    def start(self) -> CostMeter:
        self._cpu0, self._wall0 = time.process_time(), time.monotonic()
        if self._share is not None:
            self._share.join(self)
        current, self._peak_before = memory()
        self._max = current or 0
        self._thread = threading.Thread(target=self._sample, name="due-cost-meter", daemon=True)
        self._thread.start()
        return self

    def _sample(self) -> None:
        while not self._stop.wait(self.interval_s):
            current, _ = memory()
            if current:
                with self._lock:
                    self._max = max(self._max, current)

    def snapshot(self) -> dict[str, Any]:
        """{peak_mb, cpu_s, wall_s} so far. `peak_mb` is None when the OS reports no memory figures."""
        current, peak = memory()
        with self._lock:
            highest = max(self._max, current or 0)
        if peak is not None and (self._peak_before is None or peak > self._peak_before or not highest):
            # the process peak rose during this window (or nothing better is known): it happened here
            highest = max(highest, peak)
        figures: dict[str, Any] = {
            "peak_mb": round(highest / MIB, 1) if highest else None,
            "cpu_s": round(time.process_time() - self._cpu0, SECONDS_DIGITS),
            "wall_s": round(time.monotonic() - self._wall0, SECONDS_DIGITS),
        }
        if self._share is not None:
            cpu, parallel = self._share.leave(self) if self._stopped else self._share.current(self)
            figures["cpu_s"] = round(cpu, SECONDS_DIGITS)
            figures["parallel"] = parallel  # >1: peak_mb is the process's, shared with other units
        return figures

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
        self._stopped = True
        return self.snapshot()
