"""Which job may start now (ADR-012 §3): concurrency inside one `due run`, sized by evidence.

A job is one partition's windows of one stream, run in order. Jobs run in parallel when:
- fewer than `run.max_concurrency` are running;
- memory is not under pressure, and the job's expected memory fits under the soft budget on top of
  what the running jobs are expected to reach;
- the expected CPU of the running jobs plus this one stays within `internal.resources.max_cpu`
  (one Python process uses about one core: CPU-bound jobs gain nothing from running together,
  while I/O-bound ones — most API calls — do).

Expected costs come from the table's recorded history (M9 stage 1); a table that has never run gets
`internal.resources.new_unit`. A job always starts when nothing else is running, so none waits forever.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from due.resources import Budget
from due.units import parse_duration, parse_size

_MIB = 1024 * 1024  # due: allow-literal — bytes per MiB (unit conversion)


def _settings() -> dict[str, Any]:
    from due.spec.loader import builtin_defaults

    resources: dict[str, Any] = builtin_defaults()["internal"]["resources"]
    return resources


@dataclass(frozen=True)
class Expected:
    memory_bytes: int
    """Memory the job is expected to add on top of the process's baseline."""
    cpu: float
    """Share of one core the job is expected to keep busy (cpu_s / wall_s), 0..1."""
    known: bool
    """From recorded history (True) or the default for tables that have never run (False)."""


def expected(
    states: Iterable[dict[str, Any]], base_bytes: int | None, *, row_group_bytes: int | None = None
) -> Expected:
    """The cost to plan for, from the `history` of the job's partition states (worst recent run).

    Without history, `internal.resources.new_unit`; a Parquet table (`row_group_bytes` given) also buffers
    a row group plus Arrow and encoder state, so it adds `parquet_row_groups` x its row group.
    """
    s = _settings()
    costs = [
        h["cost"]
        for state in states
        for h in (state or {}).get("history", [])
        if isinstance(h, dict) and isinstance(h.get("cost"), dict)
    ]
    if not costs:
        memory = parse_size(s["new_unit"]["memory"])
        if row_group_bytes:
            memory += int(float(s["new_unit"]["parquet_row_groups"]) * row_group_bytes)
        return Expected(memory, float(s["new_unit"]["cpu"]), False)
    floor_mem, floor_cpu = parse_size(s["min_unit"]["memory"]), float(s["min_unit"]["cpu"])
    peaks = [float(c["peak_mb"]) * _MIB for c in costs if isinstance(c.get("peak_mb"), int | float)]
    memory = max(floor_mem, int(max(peaks) - (base_bytes or 0))) if peaks else floor_mem
    # a sub-second run is mostly interpreter start-up: its cpu/wall ratio says nothing about the table
    min_wall = parse_duration(s["min_unit"]["wall"]).total_seconds()
    timed = [
        c
        for c in costs
        if isinstance(c.get("cpu_s"), int | float)
        and isinstance(c.get("wall_s"), int | float)
        and c["wall_s"]
    ]
    ratios = [float(c["cpu_s"]) / float(c["wall_s"]) for c in timed if float(c["wall_s"]) >= min_wall]
    if ratios:
        cpu = min(1.0, max(floor_cpu, max(ratios)))
    else:  # only short runs (light) or no timings at all (unknown: be conservative)
        cpu = floor_cpu if timed else float(s["new_unit"]["cpu"])
    return Expected(memory, cpu, True)


@dataclass
class Admission:
    budget: Budget
    max_concurrency: int
    memory: Callable[[], tuple[int | None, int | None]]
    base_bytes: int | None = None
    max_cpu: float = 0.0

    def __post_init__(self) -> None:
        if not self.max_cpu:
            self.max_cpu = float(_settings()["max_cpu"])

    def why_not(self, job: Expected, running: list[Expected]) -> str | None:
        """None when the job may start now; otherwise the reason it waits."""
        if not running:
            return None  # always make progress
        if len(running) >= self.max_concurrency:
            return f"run.max_concurrency ({self.max_concurrency}) reached"
        current = self.memory()[0]
        if current is not None:
            if current >= self.budget.soft_bytes:
                return "memory under pressure"
            projected = max(current, (self.base_bytes or 0) + sum(r.memory_bytes for r in running))
            if projected + job.memory_bytes > self.budget.soft_bytes:
                return "not enough memory left in the budget"
        cpu = sum(r.cpu for r in running) + job.cpu
        if cpu > self.max_cpu and not math.isclose(cpu, self.max_cpu):
            return "CPU: the running jobs already keep a core busy"
        return None
