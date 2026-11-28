"""Run events (LLD §4.10): the single input for alerts, JSON logs, the HTML report and lineage."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

SEVERITY: dict[str, str] = {
    "run.started": "info",
    "run.succeeded": "info",
    "run.failed": "error",
    "stream.failed": "error",
    "integrity.failed": "error",
    "integrity.warned": "warning",
    "volume.collapsed": "warning",
    "records.rejected": "warning",
    "limit.exceeded": "error",
    "page.poisoned": "error",
    "circuit.opened": "error",
    "lock.skipped": "warning",
    "lock.stale_taken": "warning",
    "commit.superseded": "info",
    "pii.detected": "warning",
    "pii.unsalted": "warning",
}
RANK = {severity: i for i, severity in enumerate(("error", "warning", "info"))}


@dataclass
class Event:
    event: str
    run_id: str
    message: str = ""
    source: str | None = None
    stream: str | None = None
    partition: str | None = None
    data: dict[str, Any] = field(default_factory=dict)
    ts: str = field(default_factory=lambda: datetime.now(UTC).isoformat().replace("+00:00", "Z"))

    @property
    def severity(self) -> str:
        return SEVERITY.get(self.event, "info")

    @property
    def where(self) -> str:
        if self.source is None:
            return "run"
        label = f"{self.source}.{self.stream}"
        return f"{label} [{self.partition}]" if self.partition else label

    def as_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["severity"] = self.severity
        return {k: v for k, v in out.items() if v not in (None, "", {})}


def _unit_events(run_id: str, unit: Any) -> list[Event]:
    here = {"source": unit.source, "stream": unit.stream, "partition": unit.partition}
    found: list[Event] = []
    for raw in getattr(unit, "events", []):
        name = str(raw.get("event"))
        data = {k: v for k, v in raw.items() if k not in ("event", "message")}
        message = str(raw.get("message") or "")
        if raw.get("check"):
            message = f"{raw['check']}: {message}"
        if name == "pii.detected":
            message = (
                f"field '{raw.get('field')}' looks like {raw.get('detector')}; applied {raw.get('action')}"
            )
        found.append(Event(name, run_id, message, data=data, **here))
    names = {e.event for e in found}
    if unit.status == "failed" and "integrity.failed" not in names:
        found.append(
            Event("stream.failed", run_id, str(unit.error or "failed"), data={"window": unit.window}, **here)
        )
    elif unit.status == "limit":
        found.append(Event("limit.exceeded", run_id, str(unit.error or ""), **here))
    elif unit.status == "skipped":
        found.append(Event("lock.skipped", run_id, str(unit.error or ""), **here))
    if unit.superseded:
        found.append(
            Event(
                "commit.superseded",
                run_id,
                f"window {unit.window} replaced attempt {unit.superseded}",
                data={"window": unit.window, "attempt": unit.attempt, "superseded": unit.superseded},
                **here,
            )
        )
    return found


def collect(result: Any) -> list[Event]:
    """All events of a finished run, in order: started, per-unit/stream events, then the outcome."""
    run_id = result.run_id
    events = [Event("run.started", run_id, f"run {run_id} started")]
    if result.started_at:
        events[0].ts = str(result.started_at).replace("+00:00", "Z")
    for raw in getattr(result, "notices", []):
        events.append(
            Event(raw["event"], run_id, raw.get("message", ""), raw.get("source"), raw.get("stream"))
        )
    for unit in result.units:
        events += _unit_events(run_id, unit)
    committed = sum(1 for u in result.units if u.status == "committed")
    outcome = "run.failed" if result.exit_code else "run.succeeded"
    summary = f"{committed} of {len(result.units)} unit(s) committed; exit code {result.exit_code}"
    events.append(Event(outcome, run_id, summary, data={"exit_code": result.exit_code}))
    return events
