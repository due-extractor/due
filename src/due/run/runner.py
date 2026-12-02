"""`due run`: extract selected streams into the lake with the commit protocol (ADR-002).

Per stream: lease lock → recovery → plan units → for each unit: extract pages → per record
(key/cursor, window filter, PII, hash, dedup, key index) → part files (uploaded to staging as they
close, with resume checkpoints at page boundaries) → commit: staged manifest → superseded attempt
to trash → publish → pointer → committed manifest → key index → state LAST.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import AsyncExitStack, aclosing
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from due import __version__
from due.decode import DecodeInput, decode_records
from due.errors import (
    CircuitOpenError,
    ConfigError,
    DueError,
    Issue,
    LimitExceeded,
    LockHeld,
    StorageError,
    TransientHTTPError,
)
from due.http.client import HttpClient
from due.http.clock import Clock
from due.http.limits import LimitTracker
from due.http.request import RequestParts
from due.integrity import PiiGuard, UnitStats, evaluate
from due.integrity.checks import failed
from due.lake.keyindex import KeyIndex
from due.lake.layout import StreamLayout, run_summary
from due.lake.lock import LeaseLock
from due.lake.store import Store, open_store
from due.lake.ulid import new_ulid
from due.lake.writer import PartInfo, PartWriter, check_destination
from due.resources import ACTIVE, Budget, Guard, resolve
from due.run.admission import Admission, Expected, expected
from due.run.cost import CostMeter, SharedCpu, memory
from due.run.planner import UnitPlan, plan_stream
from due.run.records import (
    MISSING,
    RecordContext,
    canonical_hash,
    get_path,
    in_window,
    normalise,
    parse_cursor,
    record_key,
    stream_pii,
)
from due.run.spill import SpillMap, pack, unpack
from due.secrets import SecretResolver
from due.sources import Page, Poisoned, StreamExtractor
from due.sources.window import Window
from due.spec import models as m
from due.spec.loader import EffectiveSource, LoadedProject, builtin_defaults
from due.spec.params import param_defaults
from due.spec.templating import TemplateEngine
from due.units import format_duration, parse_duration

_EXIT_FAILED, _EXIT_LIMIT = 1, 3  # due: allow-literal — CLI exit-code contract (errors.ExitCode)
_COUNTS = (
    "fetched",
    "written",
    "inserted",
    "updated",
    "skipped_overlap",
    "deduped",
    "rejected",
    "out_of_window",
    "pages",
    "poisoned_pages",
)


class FaultInjected(BaseException):
    """Simulated crash for the G1–G7 test suite (only when DUE_TESTING=1)."""


def fault(point: str) -> None:
    if os.environ.get("DUE_TESTING") == "1" and point in os.environ.get("DUE_FAULTS", "").split(","):
        raise FaultInjected(point)


@dataclass
class UnitResult:
    source: str
    stream: str
    partition: str | None
    window: str
    status: str  # committed | up_to_date | planned | skipped | failed | limit
    attempt: str | None = None
    counts: dict[str, int] = field(default_factory=dict)
    superseded: str | None = None
    error: str | None = None
    watermark: Any = None
    kind: str = ""
    window_start: Any = None
    window_end: Any = None
    partition_values: dict[str, Any] = field(default_factory=dict)
    resumed: bool = False
    integrity: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    cost: dict[str, Any] = field(default_factory=dict)
    """peak_mb, cpu_s, wall_s, requests, throttled (ADR-012 §1); also kept for failed units."""
    attempts: int = 1
    """Whole-unit attempts this run (`retry.stream_attempts`): more than 1 after a transient failure."""


@dataclass
class RunResult:
    run_id: str
    lake: str
    units: list[UnitResult] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    started_at: str | None = None
    notices: list[dict[str, Any]] = field(default_factory=list)
    """Stream-level events raised while running (e.g. lock.stale_taken); input for `observe.collect`."""
    events: list[dict[str, Any]] = field(default_factory=list)
    """Every event of the finished run (LLD §4.10), filled by `observe.finish`."""
    alerts: dict[str, Any] = field(default_factory=dict)
    report: str | None = None
    budget: dict[str, Any] = field(default_factory=dict)
    """The memory budget this run used and the limits derived from it (ADR-012 §2)."""

    @property
    def exit_code(self) -> int:
        statuses = {u.status for u in self.units}
        if "limit" in statuses:
            return _EXIT_LIMIT
        return _EXIT_FAILED if "failed" in statuses else 0


# ---------------------------------------------------------------- helpers


def spec_hash(stream: m.Stream) -> str:
    text = json.dumps(stream.model_dump(mode="json", by_alias=True), sort_keys=True, default=str)
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_records(store: Store, paths: Sequence[str]) -> list[dict[str, Any]]:
    """Read DUE part files (any format) back from the lake."""
    out: list[dict[str, Any]] = []
    for rel in paths:
        data = store.read_bytes(rel)
        if data is not None:
            out += list(decode_records(DecodeInput(data, None, rel), m.Decode(format="auto"), None, "value"))
    return out


def committed_files(store: Store, layout: StreamLayout) -> list[str]:
    """Part files of the newest committed window per partition (input for children / matrix_from)."""
    files: list[str] = []
    for part in store.list_dir(f"{layout.meta}/current"):
        names = store.list_dir(f"{layout.meta}/current/{part}")
        pointers = [store.read_json(f"{layout.meta}/current/{part}/{n}")[0] for n in names]
        live = [
            p
            for p in pointers
            if isinstance(p, dict) and not str(p.get("window", "")).startswith("snapshot@")
        ]
        if live:
            newest = max(live, key=lambda p: str(p.get("committed_at")))
            files += [
                f for f in store.list_files(str(newest["path"])) if f.rsplit("/", 1)[-1].startswith("part-")
            ]
    return files


def _order(names: Sequence[str], streams: Mapping[str, m.Stream]) -> list[str]:
    """Parents and matrix_from feeders before the streams that read them (within one source)."""
    out: list[str] = []

    def deps(name: str) -> list[str]:
        s = streams[name]
        found = [s.parent.stream if s.parent else None, s.matrix_from.stream if s.matrix_from else None]
        return [d for d in found if d and d in names]

    def visit(name: str, trail: tuple[str, ...] = ()) -> None:
        if name in out or name in trail:
            return
        for dep in deps(name):
            visit(dep, (*trail, name))
        out.append(name)

    for name in names:
        visit(name)
    return out


def _parts_json(parts: RequestParts | None) -> dict[str, Any] | None:
    if parts is None:
        return None
    data = asdict(parts)
    if isinstance(data.get("content"), bytes):
        data["content"] = data["content"].decode("utf-8", "replace")
    return data


def _parts_from(data: Mapping[str, Any]) -> RequestParts:
    return RequestParts(**{k: v for k, v in data.items() if k in RequestParts.__dataclass_fields__})


# ---------------------------------------------------------------- recovery


def recover(store: Store, layout: StreamLayout) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """Under the lock: keep resumable staged attempts (G6), drop other orphans, and roll state forward
    when a crash happened after the pointer was written but before state (ADR-002)."""
    notes: list[str] = []
    resumable: dict[str, dict[str, Any]] = {}
    for attempt in store.list_dir(f"{layout.meta}/staging"):
        manifest, _ = store.read_json(layout.manifest(attempt))
        if not isinstance(manifest, dict) or not isinstance(manifest.get("window"), dict):
            had_files = bool(store.list_files(layout.staging(attempt)))
            store.delete(layout.manifest(attempt))
            store.remove_tree(layout.staging(attempt))
            if had_files or manifest is not None:  # an empty leftover folder is not an attempt
                notes.append(f"removed unfinished attempt {attempt}")
            continue
        if manifest.get("status") in ("committed", "superseded"):  # crashed after commit, before cleanup
            store.remove_tree(layout.staging(attempt))
            continue
        if manifest.get("checkpoint") and not manifest.get("committing"):
            resumable[attempt] = manifest  # G6: continue later from the checkpoint
            continue
        pointer_path = layout.pointer(manifest.get("partition"), manifest["window"]["id"])
        pointer, _ = store.read_json(pointer_path)
        if isinstance(pointer, dict) and pointer.get("attempt") == attempt:
            # crashed after the pointer flip: the commit happened; finish its bookkeeping
            manifest.update(status="committed", committed_at=pointer.get("committed_at"), committing=False)
            store.write_json(layout.manifest(attempt), manifest)
            notes.append(f"completed commit of attempt {attempt}")
        else:
            # crashed before the pointer flip: undo publish, restore a superseded attempt from trash (G1)
            store.remove_tree(str(manifest.get("path", "")))
            if manifest.get("rejected_path"):
                store.remove_tree(str(manifest["rejected_path"]))
            if isinstance(pointer, dict):
                old = str(pointer["attempt"])
                if not store.list_files(str(pointer["path"])) and store.list_files(
                    f"{layout.trash(old)}/data"
                ):
                    store.move_tree(f"{layout.trash(old)}/data", str(pointer["path"]))
                    notes.append(f"restored attempt {old} from trash")
            store.delete(layout.manifest(attempt))
            notes.append(f"removed unfinished attempt {attempt} (rolled back)")
        store.remove_tree(layout.staging(attempt))
    for part in store.list_dir(f"{layout.meta}/current"):
        slug = None if part == "_default" else part
        state, version = store.read_json(layout.state(slug))
        state = state or {}
        changed = False
        for name in store.list_dir(f"{layout.meta}/current/{part}"):
            pointer, _ = store.read_json(f"{layout.meta}/current/{part}/{name}")
            if not isinstance(pointer, dict):
                continue
            win = pointer["window"]
            if state.get("windows", {}).get(win, {}).get("attempt") == pointer["attempt"]:
                continue
            manifest, _ = store.read_json(layout.manifest(pointer["attempt"]))
            if isinstance(manifest, dict) and manifest.get("status") == "committed":
                after = manifest.get("watermark", {}).get("after")
                advance(
                    state,
                    win,
                    int(manifest["window"]["seq"]),
                    pointer["attempt"],
                    after,
                    manifest.get("snapshot_at"),
                    (manifest.get("counts") or {}).get("fetched"),
                    manifest.get("cost"),
                )
                changed = True
                notes.append(f"rolled state forward to attempt {pointer['attempt']} (window {win})")
        if changed:
            store.put_if_match(layout.state(slug), state, version)
    return notes, resumable


def _run_cost(figures: dict[str, Any], units: list[UnitResult]) -> dict[str, Any]:
    """The whole run: the process meter, at least the highest unit peak, and every unit's requests."""
    peaks = [u.cost["peak_mb"] for u in units if isinstance(u.cost.get("peak_mb"), int | float)]
    if peaks and (figures.get("peak_mb") is None or max(peaks) > figures["peak_mb"]):
        figures["peak_mb"] = max(peaks)  # the run meter samples coarsely; a unit may have seen higher
    figures["requests"] = sum(int(u.cost.get("requests", 0)) for u in units)
    figures["throttled"] = sum(int(u.cost.get("throttled", 0)) for u in units)
    return figures


def _sample_interval() -> float:
    return parse_duration(builtin_defaults()["internal"]["resources"]["sample_interval"]).total_seconds()


def advance(
    state: dict[str, Any],
    window_id: str,
    seq: int,
    attempt: str,
    watermark: Any,
    snapshot_at: str | None = None,
    fetched: int | None = None,
    cost: Mapping[str, Any] | None = None,
) -> None:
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
    if snapshot_at is not None:
        state["last_snapshot"] = {"seq": seq, "at": snapshot_at}
    elif fetched is not None:  # volume_collapse baseline (SPEC §3.8): recent committed counts
        entry: dict[str, Any] = {"window": window_id, "fetched": fetched}
        if cost:
            entry["cost"] = dict(cost)  # what this table needed last time (ADR-012 §1)
        history = [*state.get("history", []), entry]
        state["history"] = history[-int(builtin_defaults()["internal"]["lake"]["history_runs_kept"]) :]
    state["updated_at"] = datetime.now(UTC).isoformat()
    state["format"] = 1


# ---------------------------------------------------------------- unit execution


@dataclass
class _Work:
    """Mutable bookkeeping of one attempt."""

    counts: dict[str, int]
    seen: SpillMap  # dedup key -> pack(hash prefix, cursor); spills to SQLite (ADR-003)
    max_cursor: Any = None
    seen_segments: list[str] = field(default_factory=list)
    fields: dict[str, set[str]] = field(default_factory=dict)
    events: list[dict[str, Any]] = field(default_factory=list)
    """Alert events raised while extracting (poisoned pages)."""


Progress = Callable[[dict[str, Any]], None]
"""Optional live-progress callback (`due ui` streams it). Receives small JSON-ready dicts."""


class UnitRunner:
    def __init__(
        self,
        *,
        store: Store,
        layout: StreamLayout,
        stream: m.Stream,
        client: HttpClient,
        project: LoadedProject,
        run_id: str,
        pii: PiiGuard,
        lock: LeaseLock,
        clock: Clock,
        progress: Progress | None = None,
        budget: Budget | None = None,
        share: SharedCpu | None = None,
    ) -> None:
        self.progress = progress
        self.budget = budget or resolve(project.project.engine)
        self.share = share
        self.guard: Guard | None = None
        self.store, self.layout, self.stream, self.client = store, layout, stream, client
        self.project, self.run_id, self.lock, self.clock = project, run_id, lock, clock
        self.pii_template, self.pii = pii, pii
        self.hash_chars = int(builtin_defaults()["internal"]["lake"]["key_hash_chars"])
        self.spec_hash = spec_hash(stream)
        self._spills: list[SpillMap] = []
        self._meter: CostMeter | None = None
        self.last_cost: dict[str, Any] = {}
        self.last_attempt: str | None = None
        self.warnings: list[str] = []
        """Run warnings raised while extracting (the caller moves them into the run's warnings)."""

    def resumable(self) -> bool:
        s = self.stream
        return (
            s.type in ("rest", "graphql", "soap", "file")
            and s.parent is None
            and not isinstance(s.paginate, m.TimeWindowPaginator)
        )

    def _result(self, unit: UnitPlan, status: str = "failed") -> UnitResult:
        return UnitResult(
            unit.source,
            unit.stream,
            unit.partition,
            unit.window_id,
            status,
            kind=unit.kind,
            window_start=normalise(unit.window.start),
            window_end=normalise(unit.window.end),
            partition_values=unit.partition_values,
        )

    async def run(self, unit: UnitPlan, parents: list[dict[str, Any]] | None) -> UnitResult:
        result = self._result(unit)
        self.client.limits = LimitTracker(self.stream.limits, self.clock)  # per unit, stream-level limits
        resume = unit.resume if self.resumable() else None
        attempt = str(resume["attempt_id"]) if resume else new_ulid(self.clock.wall())
        result.attempt, result.resumed = attempt, resume is not None
        self.last_attempt = attempt
        flagged = dict(((resume or {}).get("checkpoint") or {}).get("pii_flagged") or {})
        self.pii = replace(self.pii_template, flagged=flagged, events=[], hashed=False)  # per unit
        local = Path(tempfile.mkdtemp(prefix=f"due-{attempt}-"))
        self.last_cost = {}
        self._meter = CostMeter(_sample_interval(), self.share).start()
        self.guard = Guard(self.budget, f"{unit.source}.{unit.stream}", memory)
        self.guard.on_pressure.append(self._spill_early)
        token = ACTIVE.set(self.guard)
        try:
            if unit.kind == "snapshot":
                done = await self._snapshot(unit, attempt, local, result)
            else:
                done = await self._extract(unit, attempt, local, result, parents, resume)
            done.cost = self._cost(final=True)
            return done
        finally:
            ACTIVE.reset(token)
            if self._meter is not None:  # the unit failed: keep its cost for the caller (last_cost)
                self._cost(final=True)
            for spill in self._spills:  # an open SQLite file can't be deleted on Windows
                spill.close()
            self._spills.clear()
            shutil.rmtree(local, ignore_errors=True)

    def _spill_early(self) -> None:
        """Memory pressure: move this unit's in-memory maps to disk now (ADR-012 §2)."""
        for spill in self._spills:
            spill.spill_now()

    def _cost(self, *, final: bool = False) -> dict[str, Any]:
        """The unit's cost so far: memory, CPU and time from the meter, requests and 429s from the client."""
        if self._meter is None:
            return dict(self.last_cost)
        figures = self._meter.stop() if final else self._meter.snapshot()
        if final:
            self._meter = None
        limits = self.client.limits
        cost = {**figures, "requests": limits.requests, "throttled": limits.throttled}
        if final:
            self.last_cost = cost
        return cost

    def _uploader(self, attempt: str, kind: str) -> Callable[[PartInfo, Path], None]:
        prefix = f"{self.layout.staging(attempt)}/{kind}"
        return lambda info, path: self.store.upload(path, f"{prefix}/{info.name}")

    # -- regular windows --------------------------------------------------

    async def _extract(
        self,
        unit: UnitPlan,
        attempt: str,
        local: Path,
        result: UnitResult,
        parents: list[dict[str, Any]] | None,
        resume: dict[str, Any] | None,
    ) -> UnitResult:
        L, stream = self.layout, self.stream
        dest = stream.destination
        cp: dict[str, Any] = (resume or {}).get("checkpoint") or {}
        group_bytes = self.budget.row_group_bytes
        batch_rows = self.budget.convert_batch_rows
        writer = PartWriter(
            local / "data",
            dest,
            on_part=self._uploader(attempt, "data"),
            parts=[PartInfo(**p) for p in cp.get("parts", [])],
            row_group_bytes=group_bytes,
            convert_batch_rows=batch_rows,
        )
        rejected = PartWriter(
            local / "rejected",
            dest,
            on_part=self._uploader(attempt, "rejected"),
            parts=[PartInfo(**p) for p in cp.get("rejected_parts", [])],
            row_group_bytes=group_bytes,
            convert_batch_rows=batch_rows,
        )
        inc = stream.incremental
        index = None
        if inc:
            index_spill = SpillMap(self.budget.keyindex_rows, local, "keyindex")
            self._spills.append(index_spill)
            index = KeyIndex.load(self.store, L.keys(unit.partition), unit.seq, index_spill)
            ceiling = self.project.project.engine.keyindex_max_rows
            if len(index) > ceiling:  # LLD §4.4: still correct (it spills to disk), but slow and large
                where = f"{unit.source}.{unit.stream}" + (f" [{unit.partition}]" if unit.partition else "")
                warning = (
                    f"{where}: the lookback key index holds {len(index):,} keys, above "
                    f"engine.keyindex_max_rows ({ceiling:,}); a shorter incremental.lookback "
                    f"(now {format_duration(inc.lookback)}) keeps it smaller and faster"
                )
                if warning not in self.warnings:  # once, even when the unit is tried again
                    self.warnings.append(warning)
        if index is not None and unit.kind == "explicit":
            self._index_stored_overlap(index, unit)
        cursor_kind = "int" if inc and inc.cursor_type == "int" else "iso8601"
        work = _Work(
            counts={**dict.fromkeys(_COUNTS, 0), **cp.get("counts", {})},
            seen=self._seen(local, attempt, cp if resume else None),
            seen_segments=list(cp.get("seen_segments", [])) if resume else [],
            max_cursor=parse_cursor(cp["max_cursor"], cursor_kind)
            if cp.get("max_cursor") is not None
            else None,
        )
        manifest = resume if resume is not None else self._manifest(unit, attempt)
        if resume is None:
            self.store.put_if_absent(L.manifest(attempt), manifest)
            self._mark(attempt)
        window = unit.window if inc is not None else None
        extractor = StreamExtractor(
            unit.stream,
            stream,
            self.client,
            vars=self.project.project.vars,
            root=self.project.root,
            workdir=local,
        )
        start = (_parts_from(cp["next"]), int(cp["number"])) if cp.get("next") else None
        if parents is not None:
            pages = extractor.pages_for_parents(parents, partition=unit.partition_values, window=window)
        else:
            pages = extractor.pages(partition=unit.partition_values, window=window, resume=start)
        ctx = RecordContext(
            unit.source,
            unit.stream,
            unit.partition,
            unit.window_id,
            self.run_id,
            attempt,
            dest.metadata_prefix,
        )
        extracted_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        checkpointed = len(writer.parts)
        reported: dict[str, int] = {}
        not_modified = False
        async with aclosing(pages) as stream_pages:
            async for page in stream_pages:
                work.counts["pages"] += 1
                not_modified = not_modified or page.not_modified
                if page.reported_total is not None:
                    reported[page.total_kind] = reported.get(page.total_kind, 0) + page.reported_total
                self.lock.renew()
                if self.guard is not None:
                    self.guard.check(f"on page {work.counts['pages']}")
                if page.poisoned is not None:
                    self._poisoned(page.poisoned, work, rejected, ctx)
                for raw in page.records:
                    self._record(raw, work, writer, rejected, index, window, ctx, extracted_at)
                if self.progress is not None:
                    self.progress(
                        {"event": "page", "source": unit.source, "stream": unit.stream,
                         "partition": unit.partition, "window": unit.window_id,
                         "pages": work.counts["pages"], "records": work.counts["fetched"]}
                    )  # fmt: skip
                if page.next_parts is not None and len(writer.parts) > checkpointed and self.resumable():
                    writer.close()  # flush so everything written so far is safely in staging
                    rejected.close()
                    checkpointed = len(writer.parts)
                    self._checkpoint(manifest, attempt, writer, rejected, work, page)
        parts, rejected_parts = writer.close(), rejected.close()
        checks = evaluate(
            stream.integrity,
            UnitStats(
                fetched=work.counts["fetched"],
                rejected=work.counts["rejected"],
                pages=work.counts["pages"],
                reported_records=reported.get("records"),
                reported_pages=reported.get("pages"),
                not_modified=not_modified,
                history=[int(h["fetched"]) for h in unit.state.get("history", [])],
            ),
        )
        result.integrity = [c.as_dict() for c in checks]
        result.events = self._events(checks) + work.events
        manifest["integrity"], manifest["pii_detected"] = result.integrity, self.pii.events
        blocking = failed(checks)
        if blocking:  # SPEC §3.8: no commit; the previous data stays current and state doesn't move
            self.store.delete(L.manifest(attempt))
            self.store.remove_tree(L.staging(attempt))
            result.counts = work.counts
            result.error = "integrity check failed: " + "; ".join(f"{c.check}: {c.message}" for c in blocking)
            return result
        if index is not None:
            index.landed = work.seen  # streamed into the index file at commit, not copied
        watermark = self._new_watermark(unit, work.max_cursor)
        manifest["fields"] = [{"path": k, "types": sorted(v)} for k, v in sorted(work.fields.items())]
        result.superseded = self._commit(
            unit, attempt, manifest, parts, rejected_parts, work.counts, watermark, index
        )
        result.status, result.counts, result.watermark = "committed", work.counts, watermark
        return result

    def _record(
        self,
        raw: dict[str, Any],
        work: _Work,
        writer: PartWriter,
        rejected: PartWriter,
        index: KeyIndex | None,
        window: Window | None,
        ctx: RecordContext,
        extracted_at: str,
    ) -> None:
        stream, counts, p = self.stream, work.counts, ctx.prefix
        counts["fetched"] += 1
        key = record_key(raw, stream.primary_key)
        cursor: Any = None
        reason = "missing primary key" if key is MISSING else None
        if reason is None and stream.incremental is not None:
            inc = stream.incremental
            try:
                cursor = parse_cursor(get_path(raw, inc.cursor_field), inc.cursor_type)
            except (ValueError, TypeError) as exc:
                reason = f"cursor '{inc.cursor_field}': {exc}"
        if reason is not None:
            rejected.write({**self.pii.apply(dict(raw)), f"{p}reject_reason": reason})
            counts["rejected"] += 1
            return
        if window is not None and not in_window(cursor, window):
            counts["out_of_window"] += 1
            return
        record = self.pii.apply(dict(raw))
        digest = canonical_hash(record)
        short = digest[: self.hash_chars]
        dedup_key = key if key is not None else digest
        stored = work.seen.get(dedup_key)
        previous = unpack(stored) if stored is not None else None
        if previous is not None and previous[0] == short:
            counts["deduped"] += 1
            return
        op = "update" if previous else (index.classify(dedup_key, short) if index else "insert")
        if op == "skip":
            counts["skipped_overlap"] += 1
            return
        work.seen.put(dedup_key, pack(short, normalise(cursor)))
        if cursor is not None and (work.max_cursor is None or cursor > work.max_cursor):
            work.max_cursor = cursor
        for k, v in record.items():
            work.fields.setdefault(k, set()).add(type(v).__name__ if v is not None else "null")
        ctx.stamp(record, cursor, extracted_at)
        record[f"{p}op"] = op
        record[f"{p}hash"] = digest
        writer.write(record)
        counts["written"] += 1
        counts["inserted" if op == "insert" else "updated"] += 1

    def _poisoned(self, page: Poisoned, work: _Work, rejected: PartWriter, ctx: RecordContext) -> None:
        """`retry.on_poison_page: skip` (LLD §6): keep the raw page in `_rejected/` and raise an alert."""
        p = ctx.prefix
        rejected.write(
            self.pii.apply(
                {f"{p}reject_reason": f"poison page: {page.reason}", f"{p}page_url": page.url,
                 f"{p}page_status": page.status, f"{p}raw": page.raw}
            )
        )  # fmt: skip
        work.counts["poisoned_pages"] += 1
        work.events.append({"event": "page.poisoned", "message": f"{page.reason}; skipped ({page.url})"})

    def _index_stored_overlap(self, index: KeyIndex, unit: UnitPlan) -> None:
        """Backfill (G2): records already stored by OTHER current windows overlapping this one are skipped.

        The lookback index only covers the recent overlap, so an old range is checked against the lake.
        The window being replaced is excluded (R1-01), and so are snapshot (tombstone-only) windows.
        """
        L, s, p = self.layout, self.store, self.stream.destination.metadata_prefix
        lo, hi = normalise(unit.window.start), normalise(unit.window.end)
        pointers_dir = L.pointers_dir(unit.partition)
        files: list[str] = []
        for name in s.list_dir(pointers_dir):
            pointer, _ = s.read_json(f"{pointers_dir}/{name}")
            if not isinstance(pointer, dict) or pointer.get("window") == unit.window_id:
                continue
            manifest, _ = s.read_json(L.manifest(str(pointer["attempt"])))
            win = (manifest or {}).get("window") or {}
            if win.get("kind") == "snapshot" or win.get("start") is None or win.get("end") is None:
                continue
            try:
                overlaps = bool(win["start"] < hi and win["end"] > lo)
            except TypeError:  # cursor kinds differ: be safe and check it
                overlaps = True
            if overlaps:
                files += [f for f in s.list_files(str(pointer["path"])) if "/part-" in f]
        for record in read_records(s, files):
            digest = record.get(f"{p}hash")
            if record.get(f"{p}op") == "delete" or not digest:
                continue
            key = record_key(record, self.stream.primary_key)
            index.add_stored(key if isinstance(key, str) else None, str(digest)[: self.hash_chars])

    def _events(self, checks: list[Any]) -> list[dict[str, Any]]:
        """Alert events of this unit (delivered by M6 alerting; recorded in the run summary now)."""
        events = [{"event": c.event, "check": c.check, "message": c.message} for c in checks if c.event]
        events += self.pii.events
        if self.pii.hashed and not self.pii.policy.salt:
            events.append(
                {
                    "event": "pii.unsalted",
                    "message": "pii.salt is empty: hashed values can be guessed; set a salt",
                }
            )
        return events

    def _mark(self, attempt: str) -> None:
        """A staging marker that survives publishing, so recovery always finds the attempt."""
        self.store.write_json(f"{self.layout.staging(attempt)}/_attempt.json", {"attempt": attempt})

    def _seen(self, local: Path, attempt: str, checkpoint: dict[str, Any] | None) -> SpillMap:
        """The attempt's dedup map; on resume, rebuilt from the checkpoint's segments in order."""
        seen = SpillMap(self.budget.dedup_keys, local, "seen", track_dirty=self.resumable())
        self._spills.append(seen)
        if checkpoint is not None:
            staged = self.layout.staging(attempt)
            # `seen.json` is the single file that 0.9 and earlier wrote at every checkpoint
            for name in ["seen.json", *checkpoint.get("seen_segments", [])]:
                data = self.store.read_bytes(f"{staged}/{name}")
                for key, value in (json.loads(data) if data else {}).items():
                    seen.put(key, value)
            seen.take_dirty()  # already saved
        return seen

    def _checkpoint(
        self,
        manifest: dict[str, Any],
        attempt: str,
        writer: PartWriter,
        rejected: PartWriter,
        work: _Work,
        page: Page,
    ) -> None:
        staged = self.layout.staging(attempt)
        # only the keys added since the last checkpoint: each checkpoint costs O(new keys), not O(all)
        segment = f"seen-{len(work.seen_segments)}.json"
        added = json.dumps(work.seen.take_dirty(), default=str).encode("utf-8")
        self.store.write_bytes(f"{staged}/{segment}", added)
        work.seen_segments.append(segment)
        manifest["checkpoint"] = {
            "next": _parts_json(page.next_parts),
            "number": page.number,
            "counts": dict(work.counts),
            "parts": [asdict(pi) for pi in writer.parts],
            "rejected_parts": [asdict(pi) for pi in rejected.parts],
            "max_cursor": normalise(work.max_cursor),
            "seen_segments": list(work.seen_segments),
            "pii_flagged": dict(self.pii.flagged),
            "at": datetime.now(UTC).isoformat(),
        }
        self.store.write_json(self.layout.manifest(attempt), manifest)
        fault("after_checkpoint")

    def _new_watermark(self, unit: UnitPlan, max_cursor: Any) -> Any:
        inc = self.stream.incremental
        if inc is None:
            return None
        if inc.cursor_type == "int":
            return normalise(max_cursor) if max_cursor is not None else unit.state.get("watermark")
        return normalise(unit.window.end)

    # -- delete detection ---------------------------------------------------

    async def _snapshot(self, unit: UnitPlan, attempt: str, local: Path, result: UnitResult) -> UnitResult:
        """Full key scan (LLD §4.5): lands only tombstones for keys gone since the last snapshot."""
        L, stream = self.layout, self.stream
        dest = stream.destination
        writer = PartWriter(
            local / "data",
            dest,
            on_part=self._uploader(attempt, "data"),
            row_group_bytes=self.budget.row_group_bytes,
            convert_batch_rows=self.budget.convert_batch_rows,
        )
        manifest = self._manifest(unit, attempt)
        self.store.put_if_absent(L.manifest(attempt), manifest)
        self._mark(attempt)
        extractor = StreamExtractor(
            unit.stream,
            stream,
            self.client,
            vars=self.project.project.vars,
            root=self.project.root,
            workdir=local,
        )
        current: set[str] = set()
        counts = dict.fromkeys(("fetched", "written", "deleted", "pages"), 0)
        async with aclosing(extractor.pages(partition=unit.partition_values)) as stream_pages:
            async for page in stream_pages:
                counts["pages"] += 1
                self.lock.renew()
                if self.guard is not None:
                    self.guard.check(f"on page {counts['pages']}")
                for raw in page.records:
                    counts["fetched"] += 1
                    key = record_key(raw, stream.primary_key)
                    if isinstance(key, str):
                        current.add(key)
        keys_path = f"{L.meta}/keys/{L.part_key(unit.partition)}/snapshot.json"
        previous_raw = self.store.read_bytes(keys_path)
        previous: set[str] = set(json.loads(previous_raw)) if previous_raw else set()
        ctx = RecordContext(
            unit.source,
            unit.stream,
            unit.partition,
            unit.window_id,
            self.run_id,
            attempt,
            dest.metadata_prefix,
        )
        at = str(normalise(unit.window.end))
        pk = stream.primary_key or []
        for key in sorted(previous - current):
            value = json.loads(key)
            tomb: dict[str, Any] = dict(zip(pk, value, strict=False)) if len(pk) > 1 else {pk[0]: value}
            ctx.stamp(tomb, unit.window.end, at)
            tomb[f"{dest.metadata_prefix}op"] = "delete"
            tomb[f"{dest.metadata_prefix}hash"] = None
            writer.write(tomb)
            counts["deleted"] += 1
            counts["written"] += 1
        parts = writer.close()
        manifest.update(snapshot_at=at, snapshot_keys=len(current))

        def save_keys() -> None:
            self.store.write_bytes(keys_path, json.dumps(sorted(current)).encode("utf-8"))

        result.superseded = self._commit(unit, attempt, manifest, parts, [], counts, None, None, save_keys)
        result.status, result.counts = "committed", counts
        return result

    # -- commit -----------------------------------------------------------

    def _manifest(self, unit: UnitPlan, attempt: str) -> dict[str, Any]:
        return {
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
            "spec_hash": self.spec_hash,
            "due_version": __version__,
            "checkpoint": None,
            "path": self.layout.data_dir(unit.dt, unit.partition, unit.window_id, attempt),
            "rejected_path": self.layout.rejected_dir(unit.dt, unit.partition, attempt),
            "supersedes": None,
            "superseded_by": None,
            "committed_at": None,
        }

    def _commit(
        self,
        unit: UnitPlan,
        attempt: str,
        manifest: dict[str, Any],
        parts: list[PartInfo],
        rejected: list[PartInfo],
        counts: dict[str, int],
        watermark: Any,
        index: KeyIndex | None,
        before_state: Callable[[], None] | None = None,
    ) -> str | None:
        L, s = self.layout, self.store
        data_dir = L.data_dir(unit.dt, unit.partition, unit.window_id, attempt)
        manifest.update(
            files=[asdict(pi) for pi in parts],
            rejected_files=[asdict(pi) for pi in rejected],
            counts=counts,
            watermark={"before": unit.state.get("watermark"), "after": watermark},
            path=data_dir,
            coercions=sorted({c for pi in parts for c in pi.coercions}),
        )
        manifest.update(checkpoint=None, committing=True, cost=self._cost())  # never resumed; cost so far
        s.write_json(L.manifest(attempt), manifest)
        fault("after_manifest_staged")
        pointer_path = L.pointer(unit.partition, unit.window_id)
        old_pointer, pointer_version = s.read_json(pointer_path)
        old = old_pointer["attempt"] if isinstance(old_pointer, dict) else None
        order = self.stream.destination.supersede_order
        if old and order == "gap_first":
            s.move_tree(str(old_pointer["path"]), f"{L.trash(old)}/data")
        fault("after_trash")
        s.move_tree(f"{L.staging(attempt)}/data", data_dir)
        if rejected:
            s.move_tree(f"{L.staging(attempt)}/rejected", L.rejected_dir(unit.dt, unit.partition, attempt))
        if old and order == "dup_first":
            s.move_tree(str(old_pointer["path"]), f"{L.trash(old)}/data")
        fault("after_publish")
        now = datetime.now(UTC).isoformat()
        pointer = {
            "format": 1,
            "window": unit.window_id,
            "attempt": attempt,
            "committed_at": now,
            "path": data_dir,
        }
        s.put_if_match(pointer_path, pointer, pointer_version)
        fault("after_pointer")
        manifest.update(
            status="committed", committed_at=now, supersedes=old, checkpoint=None, committing=False
        )
        s.write_json(L.manifest(attempt), manifest)
        if old:
            prev, _ = s.read_json(L.manifest(old))
            if isinstance(prev, dict):
                prev.update(status="superseded", superseded_by=attempt)
                s.write_json(L.manifest(old), prev)
        fault("after_manifest_committed")
        if before_state is not None:
            before_state()
        if index is not None:
            index.save(keep_from=normalise(unit.window.start))
        fault("after_keyindex")
        state, version = s.read_json(L.state(unit.partition))
        state = state or {}
        advance(
            state,
            unit.window_id,
            unit.seq,
            attempt,
            watermark,
            manifest.get("snapshot_at"),
            counts.get("fetched"),
            manifest.get("cost"),
        )
        s.put_if_match(L.state(unit.partition), state, version)  # LAST: state never ahead of data (G3)
        fault("after_state")
        s.remove_tree(L.staging(attempt))
        return old


# ---------------------------------------------------------------- orchestration


def _select(project: LoadedProject, selection: Sequence[str] | None) -> dict[str, list[str]]:
    chosen: dict[str, list[str]] = {}
    for item in selection or list(project.sources):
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


def project_resolver(project: LoadedProject, env: Mapping[str, str] | None = None) -> SecretResolver:
    return SecretResolver(
        env=os.environ if env is None else env,
        dotenv=project.root / ".env",
        defaults=param_defaults(project.project.params),
    )


def _resolve_tree(value: Any, resolver: SecretResolver) -> Any:
    if isinstance(value, str):
        return resolver.resolve(value)
    if isinstance(value, Mapping):
        return {k: _resolve_tree(v, resolver) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_tree(v, resolver) for v in value]
    return value


class Lakes:
    """Opens each stream's lake from its own resolved destination (`${}` in url and storage_options).

    Streams whose destinations resolve to the same url and options share one Store.
    """

    def __init__(self, project: LoadedProject, resolver: SecretResolver) -> None:
        self.project, self.resolver = project, resolver
        self._open: dict[str, Store] = {}

    def open(self, dest: m.Destination) -> Store:
        url = self.resolver.resolve(dest.url)
        options = _resolve_tree(dest.storage_options, self.resolver)
        key = json.dumps([url, options], sort_keys=True, default=str)
        if key not in self._open:
            try:
                self._open[key] = open_store(url, self.project.root, options)
            except StorageError as exc:
                raise StorageError(self.resolver.redact(str(exc))) from None
        return self._open[key]

    @property
    def project_lake(self) -> Store:
        """Where run summaries live: the project-level destination."""
        return self.open(self.project.project.destination)

    def for_stream(self, src: str, name: str) -> Store:
        return self.open(self.project.sources[src].streams[name].spec.destination)


def project_store(project: LoadedProject, env: Mapping[str, str] | None = None) -> Store:
    return Lakes(project, project_resolver(project, env)).project_lake


def stream_store(project: LoadedProject, src: str, name: str, env: Mapping[str, str] | None = None) -> Store:
    return Lakes(project, project_resolver(project, env)).for_stream(src, name)


RetryPlan = dict[tuple[str, str], list[tuple[dict[str, Any], Window]]]


def _bound(value: Any) -> Any:
    return parse_cursor(value, "iso8601") if isinstance(value, str) else value


def retry_plan(store: Store, run_id: str) -> RetryPlan:
    """Failed/limit units of a previous run, with their frozen windows (`due retry`)."""
    summary, _ = store.read_json(run_summary(run_id))
    if not isinstance(summary, dict):
        raise ConfigError([Issue(f"no run summary for run '{run_id}' in {store.describe()}")])
    plan: RetryPlan = {}
    for u in summary.get("units", []):
        if u.get("status") not in ("failed", "limit") or u.get("window") in (None, "-"):
            continue
        win = Window(
            _bound(u.get("window_start")),
            _bound(u.get("window_end")),
            u.get("kind") or "explicit",
            fixed_id=u["window"],
        )
        plan.setdefault((u["source"], u["stream"]), []).append((dict(u.get("partition_values") or {}), win))
    if not plan:
        raise ConfigError([Issue(f"run '{run_id}' has no failed units to retry")])
    return plan


async def run_project(
    project: LoadedProject,
    selection: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Clock | None = None,
    now: datetime | None = None,
    dry_run: bool = False,
    windows: Mapping[tuple[str, str], list[Window]] | None = None,
    retry_of: str | None = None,
    notify_transport: httpx.AsyncBaseTransport | None = None,
    progress: Progress | None = None,
) -> RunResult:
    from due import observe

    clock = clock or Clock()
    run_id = new_ulid(clock.wall())
    run_meter = CostMeter(_sample_interval()).start()
    budget = resolve(project.project.engine)
    resolver = project_resolver(project, env)
    lakes = Lakes(project, resolver)
    store = lakes.project_lake
    retry = retry_plan(store, retry_of) if retry_of else None
    if retry is not None:
        selection = [f"{s}.{n}" for (s, n) in retry]
    chosen = _select(project, selection)
    now = now or datetime.now(UTC)
    result = RunResult(run_id, store.describe(), started_at=now.isoformat())
    engine = TemplateEngine()
    if project.project.observe.otel.enabled:
        observe.require_otel()  # fail before any request (exit 2) rather than after the work
    if not dry_run:
        result.warnings += await observe.start(
            project, chosen, run_id, result.lake, resolver, notify_transport
        )
    salt = resolver.resolve(project.project.pii.salt) if project.project.pii.salt else ""
    ctx = _RunContext(
        project, lakes, result, run_id, now, engine, salt, clock, dry_run, windows, retry, progress, budget
    )
    base = memory()[0]
    ctx.share = SharedCpu()
    ctx.admission = Admission(budget, project.project.run.max_concurrency, memory, base_bytes=base)
    ctx.base_bytes = base
    result.budget = budget.as_dict()
    if progress is not None:
        progress({"event": "run.started", "run_id": run_id, "dry_run": dry_run})
    items: list[_StreamItem] = []
    async with (
        AsyncExitStack() as clients
    ):  # one client per source: its rate limiter is shared by its streams
        for src_name, names in chosen.items():
            src: EffectiveSource = project.sources[src_name]
            streams = {n: s.spec for n, s in src.streams.items()}
            for name in names:  # validate destinations up front: fail before any request
                check_destination(streams[name].destination)
            client = await clients.enter_async_context(
                HttpClient(
                    src.spec,
                    resolver=resolver,
                    engine=engine,
                    vars=project.project.vars,
                    project_root=project.root,
                    transport=transport,
                    clock=clock,
                )
            )
            for name in _order(names, streams):
                s = streams[name]
                feeders = (
                    s.parent.stream if s.parent else None,
                    s.matrix_from.stream if s.matrix_from else None,
                )
                needs = {f"{src_name}.{d}" for d in feeders if d and d in names}
                items.append(_StreamItem(src_name, name, s, client, needs))
        await ctx.run_streams(items)
    if not dry_run:
        summary: dict[str, Any] = {
            "format": 1,
            "run_id": run_id,
            "due_version": __version__,
            "profile": project.profile,
            "retry_of": retry_of,
            "started_at": now.isoformat(),
            "finished_at": datetime.now(UTC).isoformat(),
            "exit_code": result.exit_code,
            "warnings": result.warnings,
            "units": [asdict(u) for u in result.units],
            "cost": _run_cost(run_meter.stop(), result.units),
            "budget": result.budget,
        }
        await observe.finish(project, result, summary, store, resolver, chosen, notify_transport)
        store.write_json(run_summary(run_id), summary)
    else:
        run_meter.stop()
    if progress is not None:
        progress({"event": "run.finished", "run_id": run_id, "exit_code": result.exit_code})
    return result


@dataclass
class _StreamItem:
    source: str
    stream: str
    spec: m.Stream
    client: HttpClient
    needs: set[str]
    """Streams (source.stream) this one reads from: they finish first (parent, matrix_from)."""

    @property
    def key(self) -> str:
        return f"{self.source}.{self.stream}"


@dataclass
class _Job:
    """One partition's windows of one stream, run in order by one UnitRunner."""

    item: _StreamItem
    stream_index: int
    store: Store
    layout: StreamLayout
    lock: LeaseLock
    parents: Any
    units: list[tuple[int, UnitPlan]]
    expected: Expected

    @property
    def key(self) -> str:
        return self.item.key


@dataclass
class _Prepared:
    lock: LeaseLock
    jobs: list[_Job]


@dataclass
class _RunContext:
    project: LoadedProject
    lakes: Lakes
    result: RunResult
    run_id: str
    now: datetime
    engine: TemplateEngine
    salt: str
    clock: Clock
    dry_run: bool
    windows: Mapping[tuple[str, str], list[Window]] | None
    retry: RetryPlan | None
    progress: Progress | None = None
    budget: Budget | None = None
    share: SharedCpu | None = None
    admission: Admission | None = None
    base_bytes: int | None = None
    order: dict[int, tuple[int, int]] = field(default_factory=dict)
    """id(UnitResult) -> (stream index, unit index): results are reported in plan order."""

    def _tell(self, event: str, unit: UnitResult) -> None:
        if self.progress is not None:
            self.progress(
                {"event": event, "source": unit.source, "stream": unit.stream, "partition": unit.partition,
                 "window": unit.window, "status": unit.status, "error": unit.error,
                 "counts": dict(unit.counts or {})}
            )  # fmt: skip

    def _unit(self, src: str, name: str, unit: UnitPlan, status: str, error: str | None = None) -> UnitResult:
        return UnitResult(
            src,
            name,
            unit.partition,
            unit.window_id,
            status,
            error=error,
            kind=unit.kind,
            window_start=normalise(unit.window.start),
            window_end=normalise(unit.window.end),
            partition_values=unit.partition_values,
        )

    def _partition_options(self, src: str, stream: m.Stream) -> list[dict[str, Any]] | None:
        if stream.matrix_from is None:
            return None
        feeder_store = self.lakes.for_stream(src, stream.matrix_from.stream)
        feeder = read_records(
            feeder_store, committed_files(feeder_store, StreamLayout(src, stream.matrix_from.stream))
        )
        fld = stream.matrix_from.field
        values = list(dict.fromkeys(r.get(fld) for r in feeder if r.get(fld) is not None))
        if not values:
            raise ConfigError(
                [
                    Issue(
                        f"matrix_from: stream '{stream.matrix_from.stream}' has no committed data "
                        "yet; run it first"
                    )
                ]
            )
        return [{fld: v} for v in values]

    def _plan(
        self, store: Store, src: str, name: str, stream: m.Stream, layout: StreamLayout
    ) -> list[UnitPlan]:
        def plan(options: list[dict[str, Any]] | None, windows: list[Window] | None) -> list[UnitPlan]:
            return plan_stream(
                store,
                layout,
                stream,
                now=self.now,
                run_id=self.run_id,
                engine=self.engine,
                partition_options=options,
                windows=windows,
            )

        if self.retry is not None:
            units: list[UnitPlan] = []
            for values, win in self.retry.get((src, name), []):
                units += plan([values], [win])
            return units
        return plan(self._partition_options(src, stream), (self.windows or {}).get((src, name)))

    def _add(self, unit: UnitResult, stream_index: int, unit_index: int = -1) -> UnitResult:
        self.result.units.append(unit)
        self.order[id(unit)] = (stream_index, unit_index)
        return unit

    async def run_streams(self, items: list[_StreamItem]) -> None:
        """Run every stream's jobs in parallel where the admission policy allows (ADR-012 §3).

        A stream is prepared (lock, recovery, plan) once the streams it reads from are done; its jobs —
        one per partition, windows in order — then wait for admission. A stream's lock is released when
        its last job ends. An unexpected error cancels the rest, releases every lock and is re-raised.
        """
        index = {it.key: i for i, it in enumerate(items)}
        done: set[str] = set()
        started: set[str] = set()
        preparing: dict[asyncio.Task[Any], _StreamItem] = {}  # -> _Prepared | None
        running: dict[asyncio.Task[Any], _Job] = {}
        ready: list[_Job] = []
        left: dict[str, int] = {}
        prepared: dict[str, _Prepared] = {}
        interval = _sample_interval()

        def start_prepares() -> None:
            for it in items:
                if it.key not in started and it.needs <= done:
                    started.add(it.key)
                    preparing[asyncio.create_task(self._prepare(it, index[it.key]))] = it

        def finish(key: str) -> None:
            if key in prepared:
                prepared.pop(key).lock.release()
            done.add(key)

        try:
            start_prepares()
            while preparing or ready or running:
                assert self.admission is not None
                for job in list(ready):
                    if self.admission.why_not(job.expected, [j.expected for j in running.values()]) is None:
                        ready.remove(job)
                        running[asyncio.create_task(self._run_job(job))] = job
                pending = set(preparing) | set(running)
                finished, _ = await asyncio.wait(
                    pending, timeout=interval, return_when=asyncio.FIRST_COMPLETED
                )
                for task in finished:
                    if task in preparing:
                        it = preparing.pop(task)
                        prep = task.result()
                        if prep is not None:
                            prepared[it.key] = prep
                        if prep is None or not prep.jobs:
                            finish(it.key)
                        else:
                            left[it.key] = len(prep.jobs)
                            ready.extend(prep.jobs)
                    else:
                        job = running.pop(task)
                        task.result()  # unexpected errors stop the run (expected ones are unit results)
                        left[job.key] -= 1
                        if not left[job.key]:
                            finish(job.key)
                start_prepares()
        except BaseException:
            tasks = [*preparing, *running]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for key in list(prepared):
                prepared.pop(key).lock.release()
            raise
        finally:
            fallback = (len(items), 0)
            self.result.units.sort(key=lambda u: self.order.get(id(u), fallback))

    async def _prepare(self, it: _StreamItem, stream_index: int) -> _Prepared | None:
        src, name, stream = it.source, it.stream, it.spec
        layout = StreamLayout(src, name)
        store = self.lakes.for_stream(src, name)
        lock_cfg = self.project.project.run.lock
        poll = parse_duration(builtin_defaults()["internal"]["lake"]["lock_poll_interval"])
        lock = LeaseLock(store, layout.lock, self.run_id, lock_cfg.ttl, self.clock)
        try:
            await lock.acquire(lock_cfg.mode, lock_cfg.wait_timeout, poll)
        except LockHeld as exc:
            self._add(UnitResult(src, name, None, "-", "skipped", error=str(exc)), stream_index)
            return None
        if lock.stale_taken:
            self.result.notices.append(
                {"event": "lock.stale_taken", "source": src, "stream": name,
                 "message": "took over an expired lock left by a crashed or killed run"}
            )  # fmt: skip
        try:
            notes, resumable = recover(store, layout)
            self.result.warnings += [f"{src}.{name}: {n}" for n in notes]
            try:
                units = self._plan(store, src, name, stream, layout)
            except ConfigError as exc:
                self._add(UnitResult(src, name, None, "-", "failed", error=exc.summary()), stream_index)
                lock.release()
                return None
            self._adopt(store, units, resumable, stream, layout, f"{src}.{name}")
            parents = None
            if stream.parent is not None:
                parent_store = self.lakes.for_stream(src, stream.parent.stream)
                parents = read_records(
                    parent_store, committed_files(parent_store, StreamLayout(src, stream.parent.stream))
                )
        except BaseException:
            lock.release()
            raise
        groups: dict[str | None, list[tuple[int, UnitPlan]]] = {}
        for i, unit in enumerate(units):
            if unit.up_to_date:
                self._add(self._unit(src, name, unit, "up_to_date"), stream_index, i)
            elif self.dry_run:
                self._add(self._unit(src, name, unit, "planned"), stream_index, i)
            else:  # one job per partition; its windows stay in order (state advances window by window)
                groups.setdefault(unit.partition, []).append((i, unit))
        jobs = [
            _Job(it, stream_index, store, layout, lock, parents, planned,
                 expected([u.state for _, u in planned], self.base_bytes,
                          row_group_bytes=self._row_group(it.spec)))
            for planned in groups.values()
        ]  # fmt: skip
        return _Prepared(lock, jobs)

    def _row_group(self, stream: m.Stream) -> int | None:
        """A Parquet table's row-group budget (it buffers about this much more than NDJSON)."""
        if stream.destination.format != "parquet" or self.budget is None:
            return None
        return self.budget.row_group_bytes

    async def _run_job(self, job: _Job) -> None:
        it = job.item
        runner = UnitRunner(
            store=job.store,
            layout=job.layout,
            stream=it.spec,
            client=it.client,
            project=self.project,
            run_id=self.run_id,
            pii=stream_pii(it.spec, self.salt, self.project.project.pii),
            lock=job.lock,
            clock=self.clock,
            progress=self.progress,
            budget=self.budget,
            share=self.share,
        )
        for i, unit in job.units:
            self._tell("unit.started", self._unit(it.source, it.stream, unit, "running"))
            result = await self._execute(runner, unit, job.parents, it.source, it.stream)
            self.order[id(result)] = (job.stream_index, i)
            self._tell("unit.finished", result)

    async def _execute(
        self, runner: UnitRunner, unit: UnitPlan, parents: Any, src: str, name: str
    ) -> UnitResult:
        """Run one unit; after a transient failure (the API kept failing once request retries were
        used up, or the circuit opened), try the whole unit again up to `retry.stream_attempts`
        times in all, from its last page checkpoint when it has one (HLD §6, retry layer 3)."""
        retry = runner.client.source.retry
        attempts = 0
        while True:
            attempts += 1
            try:
                result = await runner.run(unit, parents)
            except LimitExceeded as exc:
                result = self._unit(src, name, unit, "limit", str(exc))
                result.cost = dict(runner.last_cost)
            except (TransientHTTPError, CircuitOpenError) as exc:
                if attempts < retry.stream_attempts:
                    await self._again(runner, unit, f"{src}.{name}", attempts, retry, exc)
                    continue
                result = self._unit(src, name, unit, "failed", str(exc))
                result.cost = dict(runner.last_cost)
            except DueError as exc:
                result = self._unit(src, name, unit, "failed", str(exc))
                result.cost = dict(runner.last_cost)
            break
        result.attempts = attempts
        self.result.warnings += runner.warnings
        runner.warnings.clear()
        self.result.units.append(result)
        return result

    async def _again(
        self, runner: UnitRunner, unit: UnitPlan, label: str, attempts: int, retry: m.Retry, exc: DueError
    ) -> None:
        """Prepare the next whole-unit attempt: resume the failed attempt from its checkpoint, or
        discard it and start fresh; then wait out the backoff and any open circuit."""
        store, layout, failed_attempt = runner.store, runner.layout, runner.last_attempt
        resume = None
        if failed_attempt is not None:
            manifest, _ = store.read_json(layout.manifest(failed_attempt))
            if (
                runner.resumable()
                and unit.kind != "snapshot"
                and isinstance(manifest, dict)
                and manifest.get("checkpoint")
                and not manifest.get("committing")
            ):
                resume = manifest
            else:
                store.delete(layout.manifest(failed_attempt))
                store.remove_tree(layout.staging(failed_attempt))
        unit.resume = resume
        pause = max(retry.backoff.max.total_seconds(), runner.client.circuit.retry_in())
        where = f"{label}" + (f" [{unit.partition}]" if unit.partition else "") + f" {unit.window_id}"
        self.result.warnings.append(
            f"{where}: attempt {attempts} of {retry.stream_attempts} failed ({exc}); trying again in "
            f"{pause:.0f}s" + (" from its last checkpoint" if resume is not None else "")
        )
        runner.lock.renew()
        await self.clock.sleep(pause)
        runner.lock.renew()

    def _adopt(
        self,
        store: Store,
        units: list[UnitPlan],
        resumable: dict[str, dict[str, Any]],
        stream: m.Stream,
        layout: StreamLayout,
        label: str,
    ) -> None:
        """Attach a resumable staged attempt to the unit of the same window (G6); discard the rest."""
        current = spec_hash(stream)
        for unit in units:
            for attempt, manifest in list(resumable.items()):
                same = (
                    manifest.get("window", {}).get("id") == unit.window_id
                    and manifest.get("partition") == unit.partition
                    and manifest.get("spec_hash") == current
                )
                if same and unit.kind != "snapshot":
                    unit.resume = manifest
                    del resumable[attempt]
        for attempt in resumable:
            store.delete(layout.manifest(attempt))
            store.remove_tree(layout.staging(attempt))
            self.result.warnings.append(
                f"{label}: discarded unfinished attempt {attempt} (window or spec changed)"
            )
