"""Integrity checks evaluated after a unit extracts and before it commits (LLD §4.8).

`fail` blocks the commit: the attempt is discarded, the previous data stays current and state does
not move. `warn` commits and reports the event.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from typing import Any, Literal

from due.spec import models as m
from due.spec.loader import builtin_defaults

Status = Literal["pass", "warn", "fail", "skipped"]


@dataclass
class UnitStats:
    fetched: int
    """Records the API returned in this unit, before dedup and overlap skip (rejected included)."""
    rejected: int
    pages: int
    reported_records: int | None = None
    """Sum of the API's own record totals (one per pagination sequence), when it reports one."""
    reported_pages: int | None = None
    """Sum of the API's own page totals, when it reports pages instead of records."""
    not_modified: bool = False
    """The server answered 304: nothing new, so count-based checks don't apply."""
    history: list[int] = field(default_factory=list)
    """`fetched` of recent committed runs of this stream partition, newest last."""


@dataclass
class CheckResult:
    check: str
    status: Status
    observed: Any = None
    expected: Any = None
    message: str = ""
    event: str | None = None
    """Alert event for M6 (integrity.failed / integrity.warned / volume.collapsed / records.rejected)."""

    def as_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.__dict__.items() if v is not None and v != ""}


def _breach(
    check: str, action: str, observed: Any, expected: Any, message: str, event: str | None = None
) -> CheckResult:
    status: Status = "fail" if action == "fail" else "warn"
    default_event = "integrity.failed" if status == "fail" else "integrity.warned"
    return CheckResult(check, status, observed, expected, message, event or default_event)


def _reconcile(spec: m.ReconcileTotal, s: UnitStats) -> CheckResult:
    name = "reconcile_total"
    if s.reported_records is not None:
        observed, expected, unit = s.fetched, s.reported_records, "records"
    elif s.reported_pages is not None:
        observed, expected, unit = s.pages, s.reported_pages, "pages"
    else:
        return CheckResult(name, "skipped", message="the API reported no total")
    if abs(observed - expected) <= spec.tolerance:
        return CheckResult(name, "pass", observed, expected)
    return _breach(
        name,
        spec.action,
        observed,
        expected,
        f"fetched {observed} {unit} but the API reported {expected} (tolerance {spec.tolerance})",
    )


def _min_records(spec: m.MinRecords, s: UnitStats) -> CheckResult:
    if s.fetched >= spec.value:
        return CheckResult("min_records", "pass", s.fetched, spec.value)
    return _breach(
        "min_records",
        spec.action,
        s.fetched,
        spec.value,
        f"fetched {s.fetched} records, expected at least {spec.value}",
    )


def _volume(spec: m.VolumeCollapse, s: UnitStats) -> CheckResult:
    name = "volume_collapse"
    need = int(builtin_defaults()["integrity"]["volume_min_history"])
    recent = s.history[-spec.lookback_runs :]
    if len(recent) < need:
        return CheckResult(name, "skipped", s.fetched, message=f"needs {need} past runs, has {len(recent)}")
    baseline = statistics.median(recent)
    floor = spec.min_ratio * baseline
    if s.fetched >= floor:
        return CheckResult(name, "pass", s.fetched, baseline)
    return _breach(
        name,
        spec.action,
        s.fetched,
        baseline,
        f"fetched {s.fetched} records, below {spec.min_ratio:g} x the median "
        f"of the last {len(recent)} runs ({baseline:g})",
        event="volume.collapsed",
    )


def _rejected(spec: m.MaxRejectedRatio, s: UnitStats) -> CheckResult:
    name = "max_rejected_ratio"
    if s.fetched == 0:
        return CheckResult(name, "pass", 0.0, spec.value)
    ratio = s.rejected / s.fetched
    if ratio <= spec.value:
        return CheckResult(name, "pass", ratio, spec.value)
    return _breach(
        name,
        spec.action,
        ratio,
        spec.value,
        f"{s.rejected} of {s.fetched} records rejected ({ratio:.2%}, limit {spec.value:.2%}); see _rejected/",
        event="records.rejected",
    )


def evaluate(spec: m.Integrity, stats: UnitStats) -> list[CheckResult]:
    """Run every configured check. A 304 (not modified) unit has nothing to count, so only
    the rejected ratio applies."""
    results: list[CheckResult] = []
    counting = not stats.not_modified
    if spec.reconcile_total is not None and counting:
        results.append(_reconcile(spec.reconcile_total, stats))
    if spec.min_records is not None and counting:
        results.append(_min_records(spec.min_records, stats))
    if spec.volume_collapse is not None and counting:
        results.append(_volume(spec.volume_collapse, stats))
    if spec.max_rejected_ratio is not None:
        results.append(_rejected(spec.max_rejected_ratio, stats))
    return results


def failed(results: list[CheckResult]) -> list[CheckResult]:
    return [r for r in results if r.status == "fail"]
