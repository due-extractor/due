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


class CostMeter:
    """Start it before the work, read `snapshot()` (or `stop()`) after. Thread-safe and cheap."""

    def __init__(self, interval_s: float) -> None:
        self.interval_s = interval_s
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._max = 0
        self._peak_before: int | None = None
        self._cpu0 = self._wall0 = 0.0

    def start(self) -> CostMeter:
        self._cpu0, self._wall0 = time.process_time(), time.monotonic()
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
        return {
            "peak_mb": round(highest / MIB, 1) if highest else None,
            "cpu_s": round(time.process_time() - self._cpu0, SECONDS_DIGITS),
            "wall_s": round(time.monotonic() - self._wall0, SECONDS_DIGITS),
        }

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
        return self.snapshot()
