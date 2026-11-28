"""`due run` (release 0.1): extract selected streams into a local lake with the commit protocol.

Per stream: lease lock → crash recovery → plan units (partition × frozen window) → for each unit:
extract pages → per record (key/cursor, window filter, PII, hash, dedup, key index) → staged part
files → commit (ADR-002: staged manifest → move superseded attempt to trash (gap_first) → publish →
pointer → committed manifest → key index → state LAST).
"""

from __future__ import annotations

import gzip
import json
import os
from collections.abc import Mapping, Sequence
from contextlib import aclosing
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from due import __version__
from due.errors import ConfigError, DueError, Issue, LimitExceeded, LockHeld
from due.http.client import HttpClient
from due.http.clock import Clock
from due.http.limits import LimitTracker
from due.lake.keyindex import KeyIndex
from due.lake.layout import StreamLayout, run_summary
from due.lake.lock import LeaseLock
from due.lake.store import LocalStore, lake_root
from due.lake.ulid import new_ulid
from due.lake.writer import PartWriter, _check_format
from due.run.planner import UnitPlan, plan_stream
from due.run.records import (
    MISSING,
    PiiPolicy,
    RecordContext,
    canonical_hash,
    get_path,
    in_window,
    normalise,
    parse_cursor,
    record_key,
    stream_pii,
)
from due.secrets import SecretResolver
from due.sources import StreamExtractor
from due.spec import models as m
from due.spec.loader import EffectiveSource, LoadedProject, builtin_defaults
from due.spec.params import param_defaults
from due.spec.templating import TemplateEngine
from due.units import parse_duration


@dataclass
class UnitResult:
    source: str
    stream: str
    partition: str | None
    window: str
    status: str  # committed | up_to_date | skipped | failed | limit
    attempt: str | None = None
    counts: dict[str, int] = field(default_factory=dict)
    superseded: str | None = None
    error: str | None = None
    watermark: Any = None


@dataclass
class RunResult:
    run_id: str
    lake: Path
    units: list[UnitResult] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        statuses = {u.status for u in self.units}
        if "limit" in statuses:
            return 3  # due: allow-literal — ExitCode.LIMIT (avoid import cycle in summaries)
        return 1 if "failed" in statuses else 0


# ---------------------------------------------------------------- helpers


def _read_ndjson(path: Path) -> list[dict[str, Any]]:
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def committed_files(store: LocalStore, layout: StreamLayout) -> list[Path]:
    """Data files of the newest committed window per partition (the parent input for children)."""
    current_root = store.path(f"{layout.meta}/current")
    files: list[Path] = []
    if not current_root.is_dir():
        return files
    for part_dir in sorted(current_root.iterdir()):
        pointers = [
            store.read_json(f"{layout.meta}/current/{part_dir.name}/{p.name}")[0] for p in part_dir.iterdir()
        ]
        pointers = [p for p in pointers if isinstance(p, dict)]
        if pointers:
            newest = max(pointers, key=lambda p: str(p.get("committed_at")))
            files += sorted(store.path(str(newest["path"])).glob("part-*"))
    return files


def _order(names: Sequence[str], streams: Mapping[str, m.Stream]) -> list[str]:
    """Parents before children (within one source)."""
    out: list[str] = []

    def visit(name: str, trail: tuple[str, ...] = ()) -> None:
        if name in out or name in trail:
            return
        parent = streams[name].parent
        if parent is not None and parent.stream in streams:
            visit(parent.stream, (*trail, name))
        out.append(name)

    for name in names:
        visit(name)
    return [
        n
        for n in out
        if n in names
        or any(
            streams[c].parent and streams[c].parent.stream == n  # type: ignore[union-attr]
            for c in names
        )
    ]


# ---------------------------------------------------------------- recovery


def recover(store: LocalStore, layout: StreamLayout) -> list[str]:
    """Under the lock: drop orphaned staging, and roll state forward when a crash happened after the
    pointer was written but before state (ADR-002 step 6)."""
    notes: list[str] = []
    for attempt in store.list_dir(f"{layout.meta}/staging"):
        manifest, _ = store.read_json(layout.manifest(attempt))
        if not isinstance(manifest, dict) or manifest.get("status") != "committed":
            store.delete(layout.manifest(attempt))
        store.remove_tree(layout.staging(attempt))
        notes.append(f"removed unfinished attempt {attempt}")
    current = store.path(f"{layout.meta}/current")
    if not current.is_dir():
        return notes
    for part_dir in current.iterdir():
        part = None if part_dir.name == "_default" else part_dir.name
        state, version = store.read_json(layout.state(part))
        state = state or {}
        changed = False
        for pfile in part_dir.iterdir():
            pointer, _ = store.read_json(f"{layout.meta}/current/{part_dir.name}/{pfile.name}")
            if not isinstance(pointer, dict):
                continue
            win = pointer["window"]
            known = state.get("windows", {}).get(win, {})
            if known.get("attempt") != pointer["attempt"]:
                manifest, _ = store.read_json(layout.manifest(pointer["attempt"]))
                if isinstance(manifest, dict) and manifest.get("status") == "committed":
                    _advance(
                        state,
                        win,
                        int(manifest["window"]["seq"]),
                        pointer["attempt"],
                        manifest.get("watermark", {}).get("after"),
                    )
                    changed = True
                    notes.append(f"rolled state forward to attempt {pointer['attempt']} (window {win})")
        if changed:
            store.put_if_match(layout.state(part), state, version)
    return notes


def _advance(state: dict[str, Any], window_id: str, seq: int, attempt: str, watermark: Any) -> None:
    windows = state.setdefault("windows", {})
    windows[window_id] = {"seq": seq, "attempt": attempt}
    keep = int(builtin_defaults()["internal"]["lake"]["state_windows_kept"])
    if len(windows) > keep:
        for old in sorted(windows, key=lambda w: windows[w]["seq"])[: len(windows) - keep]:
            del windows[old]
    state["next_seq"] = max(int(state.get("next_seq", 1)), seq + 1)
    if watermark is not None:
        current = state.get("watermark")
        try:
            state["watermark"] = watermark if current is None or watermark > current else current
        except TypeError:
            state["watermark"] = watermark
    state["updated_at"] = datetime.now(UTC).isoformat()
    state["format"] = 1


# ---------------------------------------------------------------- unit execution


class UnitRunner:
    def __init__(
        self,
        *,
        store: LocalStore,
        layout: StreamLayout,
        stream: m.Stream,
        client: HttpClient,
        project: LoadedProject,
        run_id: str,
        pii: PiiPolicy,
        lock: LeaseLock,
        clock: Clock,
    ) -> None:
        self.store, self.layout, self.stream, self.client = store, layout, stream, client
        self.project, self.run_id, self.pii, self.lock, self.clock = project, run_id, pii, lock, clock

    async def run(self, unit: UnitPlan, parents: list[dict[str, Any]] | None) -> UnitResult:
        result = UnitResult(unit.source, unit.stream, unit.partition, unit.window_id, "failed")
        self.client.limits = LimitTracker(self.stream.limits, self.clock)  # per unit, stream-level limits
        attempt = new_ulid(self.clock.wall())
        result.attempt = attempt
        staging = self.store.path(self.layout.staging(attempt))
        dest = self.stream.destination
        writer = PartWriter(staging / "data", dest)
        rejected: PartWriter | None = None
        incremental = self.stream.incremental is not None
        index = KeyIndex.load(self.store, self.layout.keys(unit.partition), unit.seq) if incremental else None
        ctx = RecordContext(
            unit.source,
            unit.stream,
            unit.partition,
            unit.window_id,
            self.run_id,
            attempt,
            dest.metadata_prefix,
        )
        counts = dict.fromkeys(
            (
                "fetched",
                "written",
                "inserted",
                "updated",
                "skipped_overlap",
                "deduped",
                "rejected",
                "out_of_window",
                "pages",
            ),
            0,
        )
        seen: dict[str, str] = {}
        max_cursor: Any = None
        window = unit.window if incremental else None
        extractor = StreamExtractor(
            unit.stream,
            self.stream,
            self.client,
            vars=self.project.project.vars,
            root=self.project.root,
            workdir=staging,
        )
        pages = (
            extractor.pages_for_parents(parents, partition=unit.partition_values, window=window)
            if parents is not None
            else extractor.pages(partition=unit.partition_values, window=window)
        )
        extracted_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        p = dest.metadata_prefix
        async with aclosing(pages) as stream_pages:
            async for page in stream_pages:
                counts["pages"] += 1
                self.lock.renew()
                for raw in page.records:
                    counts["fetched"] += 1
                    key = record_key(raw, self.stream.primary_key)
                    cursor: Any = None
                    reason = "missing primary key" if key is MISSING else None
                    if reason is None and incremental:
                        inc = self.stream.incremental
                        assert inc is not None
                        try:
                            cursor = parse_cursor(get_path(raw, inc.cursor_field), inc.cursor_type)
                        except (ValueError, TypeError) as exc:
                            reason = f"cursor '{inc.cursor_field}': {exc}"
                    if reason is not None:
                        rejected = rejected or PartWriter(staging / "rejected", dest)
                        rejected.write({**self.pii.apply(dict(raw)), f"{p}reject_reason": reason})
                        counts["rejected"] += 1
                        continue
                    if incremental and not in_window(cursor, window):
                        counts["out_of_window"] += 1
                        continue
                    record = self.pii.apply(dict(raw))
                    digest = canonical_hash(record)
                    dedup_key = key if key is not None else digest
                    previous = seen.get(dedup_key)
                    if previous == digest:
                        counts["deduped"] += 1
                        continue
                    op = (
                        "update"
                        if previous
                        else (index.classify(dedup_key, digest[: _hash_chars()]) if index else "insert")
                    )
                    if op == "skip":
                        counts["skipped_overlap"] += 1
                        continue
                    seen[dedup_key] = digest
                    if index is not None:
                        index.remember(dedup_key, digest[: _hash_chars()], normalise(cursor))
                    if cursor is not None and (max_cursor is None or cursor > max_cursor):
                        max_cursor = cursor
                    ctx.stamp(record, cursor, extracted_at)
                    record[f"{p}op"] = op
                    record[f"{p}hash"] = digest
                    writer.write(record)
                    counts["written"] += 1
                    counts["inserted" if op == "insert" else "updated"] += 1
        parts = writer.close()
        rejected_parts = rejected.close() if rejected else []
        watermark = self._new_watermark(unit, max_cursor)
        result.superseded = self._commit(unit, attempt, parts, rejected_parts, counts, watermark, index)
        result.status, result.counts, result.watermark = "committed", counts, watermark
        return result

    def _new_watermark(self, unit: UnitPlan, max_cursor: Any) -> Any:
        if self.stream.incremental is None:
            return None
        if self.stream.incremental.cursor_type == "int":
            return normalise(max_cursor) if max_cursor is not None else unit.state.get("watermark")
        return normalise(unit.window.end)

    def _commit(
        self,
        unit: UnitPlan,
        attempt: str,
        parts: list[Any],
        rejected: list[Any],
        counts: dict[str, int],
        watermark: Any,
        index: KeyIndex | None,
    ) -> str | None:
        L, s = self.layout, self.store
        data_dir = L.data_dir(unit.dt, unit.partition, unit.window_id, attempt)
        manifest: dict[str, Any] = {
            "format": 1,
            "attempt_id": attempt,
            "run_id": self.run_id,
            "status": "staged",
            "source": unit.source,
            "stream": unit.stream,
            "partition": unit.partition,
            "window": {
                "id": unit.window_id,
                "start": normalise(unit.window.start),
                "end": normalise(unit.window.end),
                "kind": unit.kind,
                "seq": unit.seq,
            },
            "due_version": __version__,
            "path": data_dir,
            "files": [asdict(pi) for pi in parts],
            "rejected_files": [asdict(pi) for pi in rejected],
            "counts": counts,
            "watermark": {"before": unit.state.get("watermark"), "after": watermark},
            "supersedes": None,
            "superseded_by": None,
            "committed_at": None,
        }
        s.put_if_absent(L.manifest(attempt), manifest)
        pointer_path = L.pointer(unit.partition, unit.window_id)
        old_pointer, pointer_version = s.read_json(pointer_path)
        old = old_pointer["attempt"] if isinstance(old_pointer, dict) else None
        if (
            old
            and self.stream.destination.supersede_order == "gap_first"
            and s.exists(str(old_pointer["path"]))
        ):
            s.move(str(old_pointer["path"]), f"{L.trash(old)}/data")
        if parts:
            s.move(f"{L.staging(attempt)}/data", data_dir)
        if rejected:
            s.move(f"{L.staging(attempt)}/rejected", L.rejected_dir(unit.dt, unit.partition, attempt))
        if (
            old
            and self.stream.destination.supersede_order == "dup_first"
            and s.exists(str(old_pointer["path"]))
        ):
            s.move(str(old_pointer["path"]), f"{L.trash(old)}/data")
        now = datetime.now(UTC).isoformat()
        s.put_if_match(
            pointer_path,
            {
                "format": 1,
                "window": unit.window_id,
                "attempt": attempt,
                "committed_at": now,
                "path": data_dir,
            },
            pointer_version,
        )
        manifest.update(status="committed", committed_at=now, supersedes=old)
        s.write_json(L.manifest(attempt), manifest)
        if old:
            prev, _ = s.read_json(L.manifest(old))
            if isinstance(prev, dict):
                prev.update(status="superseded", superseded_by=attempt)
                s.write_json(L.manifest(old), prev)
        if index is not None:
            index.save(keep_from=normalise(unit.window.start))
        state, version = s.read_json(L.state(unit.partition))
        state = state or {}
        _advance(state, unit.window_id, unit.seq, attempt, watermark)
        s.put_if_match(L.state(unit.partition), state, version)  # LAST: state never ahead of data (G3)
        s.remove_tree(L.staging(attempt))
        return old


def _hash_chars() -> int:
    return int(builtin_defaults()["internal"]["lake"]["key_hash_chars"])


# ---------------------------------------------------------------- orchestration


def _select(project: LoadedProject, selection: Sequence[str] | None) -> dict[str, list[str]]:
    chosen: dict[str, list[str]] = {}
    targets = selection or list(project.sources)
    for item in targets:
        src_name, _, stream_name = item.partition(".")
        src = project.sources.get(src_name)
        if src is None:
            raise ConfigError(
                [Issue(f"unknown source '{src_name}'; available: {', '.join(project.sources)}")]
            )
        if stream_name and stream_name not in src.streams:
            raise ConfigError([Issue(f"unknown stream '{item}'; available: {', '.join(src.streams)}")])
        names = [stream_name] if stream_name else list(src.streams)
        chosen.setdefault(src_name, [])
        chosen[src_name] += [n for n in names if n not in chosen[src_name]]
    return chosen


async def run_project(
    project: LoadedProject,
    selection: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Clock | None = None,
    now: datetime | None = None,
    dry_run: bool = False,
) -> RunResult:
    clock = clock or Clock()
    run_id = new_ulid(clock.wall())
    chosen = _select(project, selection)
    root = lake_root(project.project.destination.url, project.root)
    result = RunResult(run_id, root)
    store = LocalStore(root)
    resolver = SecretResolver(
        env=os.environ if env is None else env,
        dotenv=project.root / ".env",
        defaults=param_defaults(project.project.params),
    )
    engine = TemplateEngine()
    now = now or datetime.now(UTC)
    salt = resolver.resolve(project.project.pii.salt) if project.project.pii.salt else ""
    if project.project.pii.detect:
        result.warnings.append(
            "PII auto-detection arrives in release 0.5; only explicitly listed pii.fields "
            "are protected in this run"
        )
    lock_cfg = project.project.run.lock
    poll = parse_duration(builtin_defaults()["internal"]["lake"]["lock_poll_interval"])
    for src_name, names in chosen.items():
        src: EffectiveSource = project.sources[src_name]
        streams = {n: s.spec for n, s in src.streams.items()}
        for name in names:  # validate destinations up front: fail before any request
            _check_format(streams[name].destination)
            lake_root(streams[name].destination.url, project.root)
        async with HttpClient(
            src.spec,
            resolver=resolver,
            engine=engine,
            vars=project.project.vars,
            project_root=project.root,
            transport=transport,
            clock=clock,
        ) as client:
            for name in _order(names, streams):
                stream = streams[name]
                layout = StreamLayout(src_name, name)
                if stream.deletes is not None:
                    result.warnings.append(
                        f"{src_name}.{name}: delete detection arrives in 0.3 (not applied)"
                    )
                if stream.matrix_from is not None:
                    result.units.append(
                        UnitResult(
                            src_name, name, None, "-", "failed", error="matrix_from arrives in release 0.3"
                        )
                    )
                    continue
                lock = LeaseLock(store, layout.lock, run_id, lock_cfg.ttl, clock)
                try:
                    await lock.acquire(lock_cfg.mode, lock_cfg.wait_timeout, poll)
                except LockHeld as exc:
                    result.units.append(UnitResult(src_name, name, None, "-", "skipped", error=str(exc)))
                    continue
                try:
                    result.warnings += [f"{src_name}.{name}: {n}" for n in recover(store, layout)]
                    units = plan_stream(store, layout, stream, now=now, run_id=run_id, engine=engine)
                    parents = None
                    if stream.parent is not None:
                        parent_layout = StreamLayout(src_name, stream.parent.stream)
                        parents = [r for f in committed_files(store, parent_layout) for r in _read_ndjson(f)]
                    runner = UnitRunner(
                        store=store,
                        layout=layout,
                        stream=stream,
                        client=client,
                        project=project,
                        run_id=run_id,
                        pii=stream_pii(stream, salt),
                        lock=lock,
                        clock=clock,
                    )
                    for unit in units:
                        if unit.up_to_date:
                            result.units.append(
                                UnitResult(src_name, name, unit.partition, unit.window_id, "up_to_date")
                            )
                            continue
                        if dry_run:
                            result.units.append(
                                UnitResult(src_name, name, unit.partition, unit.window_id, "planned")
                            )
                            continue
                        try:
                            result.units.append(await runner.run(unit, parents))
                        except LimitExceeded as exc:
                            result.units.append(
                                UnitResult(
                                    src_name, name, unit.partition, unit.window_id, "limit", error=str(exc)
                                )
                            )
                        except DueError as exc:
                            result.units.append(
                                UnitResult(
                                    src_name, name, unit.partition, unit.window_id, "failed", error=str(exc)
                                )
                            )
                finally:
                    lock.release()
    if not dry_run:
        store.write_json(
            run_summary(run_id),
            {
                "format": 1,
                "run_id": run_id,
                "due_version": __version__,
                "profile": project.profile,
                "started_at": now.isoformat(),
                "finished_at": datetime.now(UTC).isoformat(),
                "exit_code": result.exit_code,
                "warnings": result.warnings,
                "units": [asdict(u) for u in result.units],
            },
        )
    return result
