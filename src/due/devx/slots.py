"""How much of a machine each table needs, as orchestrator pool slots (ADR-012 §5).

An orchestrator (Airflow) runs one `due run <table>` per task. A pool of `internal.resources.pool_slots`
stands for the machine; one slot is 1/pool_slots of its usable memory AND of its CPU cores. A table
takes `ceil(max(memory need / memory, cpu need / cores) x pool_slots)` slots, where memory need is
its measured peak x `headroom` and cpu need its measured share of a core (≤ 1; a DUE process uses at
most one). Tables that never ran get the conservative first-run estimate. Nothing is hand-set: the
capacity is detected (or given), the needs are measured.
"""

from __future__ import annotations

import math
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from due.lake.layout import StreamLayout
from due.resources import container_limit, mb
from due.run.admission import expected
from due.spec.loader import LoadedProject, builtin_defaults
from due.units import parse_size

_MIB = 1024 * 1024  # due: allow-literal — bytes per MiB (unit conversion)
_DIGITS = 2  # due: allow-literal — reporting precision of cores and CPU shares, not behaviour


def _settings() -> dict[str, Any]:
    resources: dict[str, Any] = builtin_defaults()["internal"]["resources"]
    return resources


# ---------------------------------------------------------------- the machine


@dataclass(frozen=True)
class Capacity:
    memory_bytes: int
    """Memory the tables may use together (after the reserve for the orchestrator and other services)."""
    cores: float
    source: str

    def describe(self) -> str:
        return f"{mb(self.memory_bytes)} and {self.cores:g} core(s) ({self.source})"


def _available_memory() -> tuple[int, str] | None:
    """(bytes available now, how it was found) without third-party packages."""
    if sys.platform.startswith("linux"):
        try:
            for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024, "available memory"  # due: allow-literal — KiB
        except (OSError, ValueError, IndexError):
            return None
    if sys.platform == "win32":
        import ctypes

        class Status(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = Status()
        status.dwLength = ctypes.sizeof(Status)
        if ctypes.WinDLL("kernel32").GlobalMemoryStatusEx(ctypes.byref(status)):
            return int(status.ullAvailPhys), "available memory"
        return None
    sysconf = getattr(os, "sysconf", None)  # macOS and other POSIX: total memory (no "available")
    try:
        return (
            (int(sysconf("SC_PHYS_PAGES")) * int(sysconf("SC_PAGE_SIZE")), "total memory")
            if sysconf
            else None
        )
    except (ValueError, OSError):
        return None


def _cores() -> float:
    """CPU cores this process may use: the cgroup v2 quota if set, else the CPU count."""
    quota = None
    try:
        raw = Path("/sys/fs/cgroup/cpu.max").read_text(encoding="ascii").split()
        if raw and raw[0] != "max":
            quota = int(raw[0]) / int(raw[1])
    except (OSError, ValueError, IndexError, ZeroDivisionError):
        quota = None
    count = getattr(os, "process_cpu_count", os.cpu_count)() or 1
    return round(min(quota, count), _DIGITS) if quota else float(count)


def detect_capacity() -> Capacity:
    """The machine's usable capacity: container limit, else available memory, minus the reserve."""
    s = _settings()
    found = container_limit()
    if found:
        memory, source = found
    else:
        avail = _available_memory()
        memory, source = avail if avail else (parse_size(s["default_memory"]), "default")
    usable = max(memory - parse_size(s["capacity_reserve"]), parse_size(s["min_memory"]))
    return Capacity(usable, _cores(), f"{source}, minus {s['capacity_reserve']} reserved")


def parse_capacity(text: str) -> Capacity:
    """`auto`, or explicit `memory=8GB,cpus=4` (either part may be omitted: it is then detected)."""
    if text.strip().lower() == "auto":
        return detect_capacity()
    detected = None
    parts = dict(p.split("=", 1) for p in text.replace(" ", "").split(",") if "=" in p)
    unknown = set(parts) - {"memory", "cpus"}
    if unknown or not parts:
        from due.errors import ConfigError, Issue

        raise ConfigError([Issue(f"--capacity: use 'auto' or memory=<size>,cpus=<n> (got {text!r})")])
    if "memory" not in parts or "cpus" not in parts:
        detected = detect_capacity()
    memory = parse_size(parts["memory"]) if "memory" in parts else detected.memory_bytes  # type: ignore[union-attr]
    cores = float(parts["cpus"]) if "cpus" in parts else detected.cores  # type: ignore[union-attr]
    return Capacity(memory, cores, "given" if detected is None else "given + detected")


# ---------------------------------------------------------------- the tables


@dataclass(frozen=True)
class TableNeed:
    table: str
    slots: int
    memory_bytes: int
    """Memory to plan for this table's whole process (measured peak x headroom, or the estimate)."""
    cpu: float
    basis: str
    after: tuple[str, ...]


def stream_states(project: LoadedProject, source: str, stream: str) -> list[dict[str, Any]]:
    """Every partition state of a stream (each holds its recorded run costs in `history`)."""
    from due.run.runner import Lakes, project_resolver

    store = Lakes(project, project_resolver(project)).for_stream(source, stream)
    folder = f"{StreamLayout(source, stream).meta}/state"
    states = []
    for name in store.list_files(folder):
        if name.endswith(".json"):
            data, _ = store.read_json(name)
            if isinstance(data, dict):
                states.append(data)
    return states


def table_needs(
    project: LoadedProject, capacity: Capacity, selection: list[str] | None = None
) -> list[TableNeed]:
    """Slots for every selected table, in plan order, with the tables each one waits for."""
    s = _settings()
    pool, headroom = int(s["pool_slots"]), float(s["headroom"])
    from due.resources import resolve

    row_group = resolve(project.project.engine).row_group_bytes
    needs = []
    for src_name, src in project.sources.items():
        for name, eff in src.streams.items():
            key = f"{src_name}.{name}"
            if selection and not any(key == sel or src_name == sel for sel in selection):
                continue
            spec = eff.spec
            guess = expected(
                stream_states(project, src_name, name),
                base_bytes=0,  # a task is a whole process: plan for its full peak, base included
                row_group_bytes=row_group if spec.destination.format == "parquet" else None,
            )
            memory = int(guess.memory_bytes * headroom)
            if not guess.known:
                memory += parse_size(s["process_base"])  # the estimate covers the table, not Python itself
            share = max(memory / capacity.memory_bytes, guess.cpu / capacity.cores)
            slots = min(pool, max(1, math.ceil(share * pool)))
            feeders = (
                spec.parent.stream if spec.parent else None,
                spec.matrix_from.stream if spec.matrix_from else None,
            )
            after = tuple(f"{src_name}.{f}" for f in feeders if f and f in src.streams)
            needs.append(TableNeed(key, slots, memory, round(guess.cpu, _DIGITS),
                                   "measured" if guess.known else "first-run estimate", after))  # fmt: skip
    return needs


def slot_memory(capacity: Capacity, slots: int) -> int:
    """The memory `slots` stand for: the task's DUE memory budget, so Airflow and DUE agree."""
    pool = int(_settings()["pool_slots"])
    floor = parse_size(_settings()["min_memory"])
    return max(floor, capacity.memory_bytes * slots // pool)


def plan_json(
    project: LoadedProject, capacity: Capacity, selection: list[str] | None = None
) -> dict[str, Any]:
    pool = int(_settings()["pool_slots"])
    return {
        "format": 1,
        "project": project.project.name,
        "capacity": {
            "memory_mb": capacity.memory_bytes // _MIB,
            "cores": capacity.cores,
            "source": capacity.source,
        },
        "pool_slots": pool,
        "tables": [
            {
                "table": n.table,
                "slots": n.slots,
                "memory_mb": round(n.memory_bytes / _MIB),
                "budget_mb": slot_memory(capacity, n.slots) // _MIB,
                "cpu": n.cpu,
                "basis": n.basis,
                "after": list(n.after),
            }
            for n in table_needs(project, capacity, selection)
        ],
    }
