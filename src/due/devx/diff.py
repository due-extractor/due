"""`due diff RUN_A RUN_B [source.stream]`: row-level differences between the attempts two runs
committed for the same stream partition: keys added, removed and changed (by `_due_hash`).

Superseded attempts are read from `_due/trash/` until `due prune` removes them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from due.errors import ConfigError, Issue
from due.lake.layout import StreamLayout, run_summary
from due.lake.store import Store
from due.run.records import MISSING, record_key
from due.run.runner import Lakes, project_resolver, read_records
from due.spec.loader import LoadedProject, builtin_defaults


@dataclass
class StreamDiff:
    source: str
    stream: str
    partition: str | None
    attempt_a: str
    attempt_b: str
    window_a: str
    window_b: str
    added: list[Any] = field(default_factory=list)
    removed: list[Any] = field(default_factory=list)
    changed: list[Any] = field(default_factory=list)
    unchanged: int = 0


def _summary(store: Store, run_id: str) -> dict[str, Any]:
    raw, _ = store.read_json(run_summary(run_id))
    if not isinstance(raw, dict):
        raise ConfigError([Issue(f"no run summary for run '{run_id}' (see `due runs`)")])
    return raw


def attempt_files(store: Store, layout: StreamLayout, attempt: str) -> list[str]:
    manifest, _ = store.read_json(layout.manifest(attempt))
    if not isinstance(manifest, dict):
        raise ConfigError([Issue(f"attempt {attempt} has no manifest (pruned?)")])
    candidates = [str(manifest.get("path", "")), f"{layout.trash(attempt)}/data"]
    for folder in candidates:
        files = (
            [f for f in store.list_files(folder) if f.rsplit("/", 1)[-1].startswith("part-")]
            if folder
            else []
        )
        if files:
            return files
    if (manifest.get("counts") or {}).get("written", 0) == 0:
        return []
    raise ConfigError([Issue(f"the data of attempt {attempt} is gone (pruned by retention)")])


def _index(records: list[dict[str, Any]], primary_key: list[str] | None, prefix: str) -> dict[Any, str]:
    out: dict[Any, str] = {}
    for r in records:
        key = record_key(r, primary_key) if primary_key else None
        if key is None or key is MISSING:
            key = r.get(f"{prefix}hash")
        out[key] = str(r.get(f"{prefix}hash"))
    return out


def diff_runs(
    project: LoadedProject, run_a: str, run_b: str, selection: str | None = None
) -> list[StreamDiff]:
    lakes = Lakes(project, project_resolver(project))
    store = lakes.project_lake
    a, b = _summary(store, run_a), _summary(store, run_b)
    found: list[StreamDiff] = []
    for ub in b.get("units", []):
        name = f"{ub['source']}.{ub['stream']}"
        if (
            ub.get("status") != "committed"
            or ub.get("kind") == "snapshot"
            or (selection and name != selection)
        ):
            continue
        matches = [
            ua
            for ua in a.get("units", [])
            if ua.get("status") == "committed"
            and ua["source"] == ub["source"]
            and ua["stream"] == ub["stream"]
            and ua.get("partition") == ub.get("partition")
            and ua.get("kind") != "snapshot"
        ]
        if not matches:
            continue
        ua = next((u for u in matches if u["window"] == ub["window"]), matches[0])
        if ub["source"] not in project.sources or ub["stream"] not in project.sources[ub["source"]].streams:
            continue
        stream = project.sources[ub["source"]].streams[ub["stream"]].spec
        sstore = lakes.for_stream(ub["source"], ub["stream"])
        layout = StreamLayout(ub["source"], ub["stream"])
        prefix = stream.destination.metadata_prefix
        left = _index(
            read_records(sstore, attempt_files(sstore, layout, ua["attempt"])), stream.primary_key, prefix
        )
        right = _index(
            read_records(sstore, attempt_files(sstore, layout, ub["attempt"])), stream.primary_key, prefix
        )
        d = StreamDiff(
            ub["source"],
            ub["stream"],
            ub.get("partition"),
            ua["attempt"],
            ub["attempt"],
            ua["window"],
            ub["window"],
        )
        d.added = sorted((k for k in right if k not in left), key=str)
        d.removed = sorted((k for k in left if k not in right), key=str)
        d.changed = sorted((k for k in right if k in left and right[k] != left[k]), key=str)
        d.unchanged = sum(1 for k in right if k in left and right[k] == left[k])
        found.append(d)
    if not found:
        what = f" for {selection}" if selection else ""
        raise ConfigError([Issue(f"runs {run_a} and {run_b} committed no common stream partition{what}")])
    return found


def samples() -> int:
    return int(builtin_defaults()["internal"]["devx"]["diff_samples"])
