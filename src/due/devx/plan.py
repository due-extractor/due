"""`due plan`: what a run would do (units and windows from a dry run) and what it would cost
(requests and time, estimated from the last committed run of each stream partition)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from due.run.runner import RunResult, project_store, run_project
from due.spec.loader import LoadedProject, builtin_defaults


@dataclass
class PlanRow:
    source: str
    stream: str
    partition: str | None
    window: str
    kind: str
    status: str
    requests: int | None
    seconds: float | None
    basis: str
    over_limit: str | None = None


def _history(project: LoadedProject) -> dict[tuple[str, str, str | None, bool], int]:
    """(source, stream, partition, snapshot?) → pages of the newest run that committed it."""
    store = project_store(project)
    runs_dir = str(builtin_defaults()["internal"]["observe"]["runs_dir"])
    found: dict[tuple[str, str, str | None, bool], int] = {}
    for name in sorted((n for n in store.list_dir(runs_dir) if n.endswith(".json")), reverse=True):
        summary, _ = store.read_json(f"{runs_dir}/{name}")
        for u in (summary or {}).get("units", []):
            if u.get("status") != "committed":
                continue
            key = (u["source"], u["stream"], u.get("partition"), u.get("kind") == "snapshot")
            found.setdefault(key, int((u.get("counts") or {}).get("pages", 0)))
    return found


async def plan(
    project: LoadedProject,
    selection: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[RunResult, list[PlanRow]]:
    dry = await run_project(project, selection, env=env, dry_run=True)
    history = _history(project)
    rows: list[PlanRow] = []
    for u in dry.units:
        stream = (
            project.sources[u.source].streams[u.stream].spec
            if u.stream in project.sources[u.source].streams
            else None
        )
        source = project.sources[u.source].spec
        pages = history.get((u.source, u.stream, u.partition, u.kind == "snapshot"))
        if pages is None:
            pages = history.get((u.source, u.stream, None, u.kind == "snapshot"))
        if u.status != "planned":
            requests, basis = 0, "nothing to do"
        elif pages is not None:
            requests, basis = pages, "pages of the last committed run"
        else:
            requests, basis = None, "no history yet (run once, or use `due doctor`)"
        rps = source.rate_limit.requests_per_second
        seconds = requests / rps if requests is not None and rps else None
        over = None
        cap = stream.limits.max_requests if stream is not None else None
        if cap is not None and requests is not None and requests > cap:
            over = f"exceeds limits.max_requests ({cap})"
        rows.append(
            PlanRow(
                u.source, u.stream, u.partition, u.window, u.kind, u.status, requests, seconds, basis, over
            )
        )
    return dry, rows


def totals(rows: list[PlanRow]) -> dict[str, Any]:
    known = [r for r in rows if r.requests is not None]
    return {
        "units": len(rows),
        "planned": sum(1 for r in rows if r.status == "planned"),
        "requests": sum(r.requests or 0 for r in known),
        "unknown": sum(1 for r in rows if r.requests is None),
        "seconds": sum(r.seconds or 0.0 for r in rows),
    }
