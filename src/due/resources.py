"""The memory budget of a DUE process and everything derived from it (ADR-012 §2).

`engine.memory: auto | <size>`. With `auto`, the budget is the container limit (Linux cgroup v2 or v1)
when there is one, else `internal.resources.default_memory`: a share of RAM would be unsafe on shared
hosts (Airflow LocalExecutor or Celery workers). The in-memory limits — dedup keys, key-index rows,
Parquet row group, conversion batch — scale linearly from a reference budget at which they were
measured (the perf tier), within bounds, unless the project sets them explicitly.

A `Guard` per unit enforces the budget while it runs: above the soft ratio it asks for early spilling,
above the hard ratio it fails the unit cleanly (`MemoryBudgetExceeded`) — never an OS kill — and it
refuses to parse a JSON body that would not fit.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from due.errors import DueError
from due.units import parse_size

_MIB = 1024 * 1024  # due: allow-literal — bytes per MiB (unit conversion)


class MemoryBudgetExceeded(DueError):
    """A unit went over the process memory budget; it stops cleanly (staging kept for resume)."""


def _settings() -> dict[str, Any]:
    from due.spec.loader import builtin_defaults

    resources: dict[str, Any] = builtin_defaults()["internal"]["resources"]
    return resources


def mb(n: int | float) -> str:
    return f"{n / _MIB:,.0f} MB"


# ---------------------------------------------------------------- detection


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return None


def _physical_memory() -> int | None:
    sysconf = getattr(os, "sysconf", None)  # POSIX only
    if sysconf is None:
        return None
    try:
        return int(sysconf("SC_PHYS_PAGES")) * int(sysconf("SC_PAGE_SIZE"))
    except (ValueError, OSError):
        return None


def container_limit(root: Path = Path("/")) -> tuple[int, str] | None:
    """(bytes, source) of this process's cgroup memory limit on Linux; None when unlimited or unknown.

    `root` exists for tests (a fake /proc and /sys tree).
    """
    if not sys.platform.startswith("linux") and root == Path("/"):
        return None
    cgroups = _read(root / "proc/self/cgroup") or ""
    physical = _physical_memory()

    def usable(raw: str | None) -> int | None:
        if not raw or raw == "max" or not raw.isdigit():
            return None
        value = int(raw)
        if value.bit_length() >= sys.maxsize.bit_length() - 1:  # the kernel's "no limit" sentinel (~2**63)
            return None
        return None if physical is not None and value >= physical else value  # no tighter than RAM

    for line in cgroups.splitlines():  # v2: "0::/path"
        if line.startswith("0::"):
            rel = line[len("0::") :].lstrip("/")
            for path in (root / "sys/fs/cgroup" / rel / "memory.max", root / "sys/fs/cgroup/memory.max"):
                found = usable(_read(path))
                if found:
                    return found, "container limit (cgroup v2)"
    for line in cgroups.splitlines():  # v1: "N:memory:/path" (controllers may be combined)
        _, _, rest = line.partition(":")
        controllers, found_path, path_part = rest.partition(":")
        if found_path and "memory" in controllers.split(","):
            rel = path_part.lstrip("/")
            base = root / "sys/fs/cgroup/memory"
            for path in (base / rel / "memory.limit_in_bytes", base / "memory.limit_in_bytes"):
                found = usable(_read(path))
                if found:
                    return found, "container limit (cgroup v1)"
    return None


# ---------------------------------------------------------------- the budget

_OVERRIDES = {  # derived limit -> the engine setting that overrides it when set
    "dedup_keys": "dedup_memory_records",
    "keyindex_rows": "keyindex_memory_rows",
    "row_group_bytes": "parquet_row_group_bytes",
}


@dataclass(frozen=True)
class Budget:
    bytes: int
    source: str
    dedup_keys: int
    keyindex_rows: int
    row_group_bytes: int
    convert_batch_rows: int
    soft_bytes: int
    hard_bytes: int
    json_parse_factor: float

    def describe(self) -> str:
        hint = " — set engine.memory to change it" if self.source.startswith("default") else ""
        return f"{mb(self.bytes)} ({self.source}){hint}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "mb": round(self.bytes / _MIB),
            "source": self.source,
            "dedup_keys": self.dedup_keys,
            "keyindex_rows": self.keyindex_rows,
            "row_group_mb": round(self.row_group_bytes / _MIB, 1),
            "convert_batch_rows": self.convert_batch_rows,
        }


def _scaled(reference: int, ratio: float, bounds: list[Any], size: bool = False) -> int:
    low, high = (parse_size(b) for b in bounds) if size else (int(b) for b in bounds)
    return max(low, min(high, round(reference * ratio)))


def resolve(engine: Any, *, detect: Callable[[], tuple[int, str] | None] = container_limit) -> Budget:
    """The budget for this process from the project's `engine` settings (explicit values always win)."""
    s = _settings()
    setting = getattr(engine, "memory", "auto")
    if setting is None or str(setting).lower() == "auto":
        found = detect()
        total, source = (
            found if found else (parse_size(s["default_memory"]), "default, no container limit found")
        )
    else:
        total, source = parse_size(setting), "engine.memory"
    floor = parse_size(s["min_memory"])
    if total < floor:
        from due.errors import ConfigError, Issue

        raise ConfigError([Issue(f"engine.memory {mb(total)} is below the minimum {mb(floor)}")])
    ref, bounds = s["reference"], s["bounds"]
    ratio = total / parse_size(s["reference_memory"])

    def pick(name: str, size: bool = False) -> int:
        explicit = getattr(engine, _OVERRIDES.get(name, name), None)
        if explicit is not None and explicit != "auto":
            return int(explicit)
        base = parse_size(ref[name]) if size else int(ref[name])
        return _scaled(base, ratio, bounds[name], size)

    return Budget(
        bytes=total,
        source=source,
        dedup_keys=pick("dedup_keys"),
        keyindex_rows=pick("keyindex_rows"),
        row_group_bytes=pick("row_group_bytes", size=True),
        convert_batch_rows=pick("convert_batch_rows"),
        soft_bytes=int(total * float(s["soft_ratio"])),
        hard_bytes=int(total * float(s["hard_ratio"])),
        json_parse_factor=float(s["json_parse_factor"]),
    )


# ---------------------------------------------------------------- the guard (one per running unit)


@dataclass
class Guard:
    budget: Budget
    label: str
    memory: Callable[[], tuple[int | None, int | None]]
    pressure: bool = False
    """Set once usage passed the soft ratio: callers spill early and start nothing new."""
    on_pressure: list[Callable[[], None]] = field(default_factory=list)

    def current(self) -> int | None:
        return self.memory()[0]

    def check(self, where: str = "") -> None:
        """Call at safe points (page boundaries). Adapts at the soft ratio, fails at the hard ratio."""
        used = self.current()
        if used is None:
            return
        self._fail_if_over(used, where)
        if used >= self.budget.soft_bytes and not self.pressure:
            self.pressure = True
            for act in self.on_pressure:
                act()

    def _fail_if_over(self, used: int, where: str) -> None:
        if used >= self.budget.hard_bytes:
            raise MemoryBudgetExceeded(
                f"{self.label}: memory {mb(used)} reached the budget {mb(self.budget.bytes)}"
                f"{f' while {where}' if where else ''}; raise engine.memory, use a smaller page size, "
                "or run fewer tables at once (staged data is kept: the next run resumes)"
            )

    def check_parse(self, nbytes: int, what: str = "a JSON response") -> None:
        """Refuse to parse a body whose parsed size would not fit (estimate: size × json_parse_factor)."""
        used = self.current()
        if used is None:
            return
        self._fail_if_over(used, f"before parsing {what}")  # already over: say so, not blame the body
        need = int(nbytes * self.budget.json_parse_factor)
        if used + need > self.budget.hard_bytes:
            raise MemoryBudgetExceeded(
                f"{self.label}: {what} of {mb(nbytes)} needs about {mb(need)} to parse, "
                f"but the budget is {mb(self.budget.bytes)} ({mb(used)} in use); use the API's paging "
                "if it has one, or raise engine.memory for this run"
            )


ACTIVE: ContextVar[Guard | None] = ContextVar("due_memory_guard", default=None)
"""The running unit's guard (visible to decoders and child-stream tasks of that unit)."""


def check_parse(nbytes: int, what: str = "a JSON response") -> None:
    guard = ACTIVE.get()
    if guard is not None:
        guard.check_parse(nbytes, what)
