"""`due prune` (plan §4.6): apply the retention policy. Never touches an attempt a pointer references.

Removes, per stream: superseded attempts in `_due/trash/` (and their manifests) older than
`retention.keep_days`, or beyond `retention.keep_runs` per window; and run summaries older than
`keep_days`. With both settings null (the default) nothing is deleted.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from due.lake.layout import StreamLayout
from due.lake.store import Store
from due.spec import models as m


@dataclass
class PruneReport:
    removed_attempts: list[str] = field(default_factory=list)
    removed_runs: list[str] = field(default_factory=list)
    kept_current: int = 0


def _current_attempts(store: Store, layout: StreamLayout) -> set[str]:
    live: set[str] = set()
    for part in store.list_dir(f"{layout.meta}/current"):
        for name in store.list_dir(f"{layout.meta}/current/{part}"):
            pointer, _ = store.read_json(f"{layout.meta}/current/{part}/{name}")
            if isinstance(pointer, dict):
                live.add(str(pointer["attempt"]))
    return live


def prune(
    store: Store,
    streams: list[StreamLayout],
    retention: m.Retention,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
    stream_store: Callable[[StreamLayout], Store] | None = None,
) -> PruneReport:
    """`store` holds the run summaries; `stream_store` gives each stream's own lake (default: `store`)."""
    now = now or datetime.now(UTC)
    report = PruneReport()
    if retention.keep_days is None and retention.keep_runs is None:
        return report
    cutoff = now - timedelta(days=retention.keep_days) if retention.keep_days is not None else None
    runs_store = store
    for layout in streams:
        store = stream_store(layout) if stream_store else runs_store
        live = _current_attempts(store, layout)
        report.kept_current += len(live)
        by_window: dict[str, list[tuple[str, str]]] = {}
        for attempt in store.list_dir(f"{layout.meta}/trash"):
            if attempt in live:
                continue
            manifest, _ = store.read_json(layout.manifest(attempt))
            stamp = str((manifest or {}).get("committed_at") or "")
            window = str(((manifest or {}).get("window") or {}).get("id") or "?")
            by_window.setdefault(window, []).append((stamp, attempt))
        for entries in by_window.values():
            entries.sort(reverse=True)  # newest superseded first
            for rank, (stamp, attempt) in enumerate(entries):
                too_old = cutoff is not None and stamp and datetime.fromisoformat(stamp) < cutoff
                too_many = retention.keep_runs is not None and rank >= retention.keep_runs
                if too_old or too_many:
                    report.removed_attempts.append(f"{layout.base}@{attempt}")
                    if not dry_run:
                        store.remove_tree(layout.trash(attempt))
                        store.delete(layout.manifest(attempt))
    if cutoff is not None:
        for name in runs_store.list_dir("_due/runs"):
            if not name.endswith(".json"):
                continue  # HTML reports go together with their summary below
            summary, _ = runs_store.read_json(f"_due/runs/{name}")
            finished = str((summary or {}).get("finished_at") or "")
            if finished and datetime.fromisoformat(finished) < cutoff:
                report.removed_runs.append(name.removesuffix(".json"))
                if not dry_run:
                    runs_store.delete(f"_due/runs/{name}")
                    runs_store.delete(f"_due/runs/{name.removesuffix('.json')}.html")
    return report
