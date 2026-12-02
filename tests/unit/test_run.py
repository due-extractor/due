"""Release 0.1 run path: commit protocol, rerun safety (G1–G4, R1-01), recovery, locks, PII, limits."""

from __future__ import annotations

import asyncio
import gzip
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from due.cli.main import app
from due.errors import ConfigError, LockHeld
from due.http import FakeClock
from due.lake.keyindex import KeyIndex
from due.lake.layout import StreamLayout, _safe
from due.lake.lock import LeaseLock
from due.lake.store import LocalStore, lake_root
from due.lake.ulid import new_ulid
from due.lake.writer import PartWriter
from due.run.records import PiiPolicy, get_path, in_window, parse_cursor, record_key
from due.run.runner import RunResult, recover, run_project
from due.sources.window import Window
from due.spec import models as m
from due.spec.loader import load_project

Handler = Callable[[httpx.Request], httpx.Response]
T0 = datetime(2026, 11, 28, 6, 0, tzinfo=UTC)

PROJECT = """\
spec_version: 1
name: t
pii: { detect: [], salt: "${SALT:-pepper}" }
run: { lock: { mode: skip, ttl: 15m, wait_timeout: 1m } }
"""


def source(stream_body: str, name: str = "items", extra_streams: str = "") -> str:
    body = "".join(f"    {line}\n" for line in stream_body.strip().splitlines())
    return (f"spec_version: 1\nsource: {{ name: demo, base_url: https://api.test }}\nstreams:\n  {name}:\n{body}"
            + extra_streams)  # fmt: skip


def run(root: Path, handler: Handler, *, now: datetime = T0, selection: list[str] | None = None,
        clock: FakeClock | None = None, dry_run: bool = False) -> RunResult:  # fmt: skip
    project = load_project(root, env={})
    return asyncio.run(run_project(project, selection, env={}, transport=httpx.MockTransport(handler),
                                   now=now, clock=clock or FakeClock(), dry_run=dry_run))  # fmt: skip


def lake(root: Path) -> LocalStore:
    return LocalStore(root / "lake")


def data_rows(root: Path, stream: str = "items") -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for f in sorted((root / "lake" / "demo" / stream / "data").rglob("part-*")):
        opener = gzip.open if f.suffix == ".gz" else open
        with opener(f, "rt", encoding="utf-8") as fh:  # type: ignore[operator]
            rows += [json.loads(line) for line in fh]
    return rows


# ---------------------------------------------------------------- full refresh + commit protocol


def test_full_refresh_commit_and_rerun_replaces(make_project: Any) -> None:
    root = make_project(
        PROJECT, {"demo.yaml": source("request: { path: /x }\nprimary_key: id\nfull_refresh: { grain: day }")}
    )
    first = run(root, lambda r: httpx.Response(200, json=[{"id": 1, "v": "a"}, {"id": 2, "v": "b"}]))
    u = first.units[0]
    assert (u.status, u.counts["written"], u.window) == (
        "committed",
        2,
        "full@2026-11-28",
    ) and first.exit_code == 0
    s, L = lake(root), StreamLayout("demo", "items")
    pointer, _ = s.read_json(L.pointer(None, u.window))
    assert pointer["attempt"] == u.attempt
    rows = data_rows(root)
    assert {r["_due_op"] for r in rows} == {"insert"} and rows[0]["_due_window"] == "full@2026-11-28"
    assert rows[0]["_due_hash"] and rows[0]["_due_attempt_id"] == u.attempt and rows[0]["_due_cursor"] is None

    second = run(root, lambda r: httpx.Response(200, json=[{"id": 1, "v": "a2"}]))
    v = second.units[0]
    assert v.superseded == u.attempt
    assert [r["v"] for r in data_rows(root)] == ["a2"]  # window replaced, not appended (G2)
    old, _ = s.read_json(L.manifest(u.attempt))
    assert old["status"] == "superseded" and old["superseded_by"] == v.attempt
    assert (root / "lake" / L.trash(u.attempt) / "data").is_dir()
    state, _ = s.read_json(L.state(None))
    assert state["windows"]["full@2026-11-28"] == {"seq": 1, "attempt": v.attempt}  # seq reused on rerun
    summary, _ = s.read_json(f"_due/runs/{second.run_id}.json")
    assert summary["exit_code"] == 0 and summary["units"][0]["status"] == "committed"


def test_dup_first_order_and_no_compression(make_project: Any) -> None:
    root = make_project(PROJECT, {"demo.yaml": source(
        "request: { path: /x }\nprimary_key: id\ndestination: { supersede_order: dup_first, compression: none, part_max_records: 2 }")})  # fmt: skip
    run(root, lambda r: httpx.Response(200, json=[{"id": i} for i in range(5)]))
    files = sorted((root / "lake" / "demo" / "items" / "data").rglob("part-*"))
    assert [f.name for f in files] == ["part-00000.ndjson", "part-00001.ndjson", "part-00002.ndjson"]
    run(root, lambda r: httpx.Response(200, json=[{"id": 9}]))
    assert [r["id"] for r in data_rows(root)] == [9]


# ---------------------------------------------------------------- incremental, lookback, R1-01

INCR = ("request: { path: /x }\nprimary_key: id\n"
        "incremental: { cursor_field: updated, param: since, start: '2026-11-28T00:00:00Z', lookback: 1h, safety_lag: 0s }")  # fmt: skip


def test_incremental_windows_overlap_skip_update_insert(make_project: Any) -> None:
    root = make_project(PROJECT, {"demo.yaml": source(INCR)})
    v1 = [
        {"id": 1, "updated": "2026-11-28T05:30:00Z", "x": "a"},
        {"id": 2, "updated": "2026-11-28T05:50:00Z", "x": "b"},
    ]
    first = run(root, lambda r: httpx.Response(200, json=v1), now=T0)
    assert (
        first.units[0].window == "20261128T000000Z_20261128T060000Z" and first.units[0].counts["written"] == 2
    )
    seen: list[str] = []

    def second_api(r: httpx.Request) -> httpx.Response:
        seen.append(r.url.params["since"])
        return httpx.Response(200, json=[
            {"id": 1, "updated": "2026-11-28T05:30:00Z", "x": "a"},          # unchanged in overlap → skip
            {"id": 2, "updated": "2026-11-28T06:10:00Z", "x": "b2"},         # changed → update
            {"id": 3, "updated": "2026-11-28T06:20:00Z", "x": "c"},          # new → insert
            {"id": 4, "updated": "2026-11-28T03:00:00Z", "x": "old"},        # before window → ignored
        ])  # fmt: skip

    second = run(root, second_api, now=T0 + timedelta(hours=1))
    c = second.units[0].counts
    assert second.units[0].window == "20261128T050000Z_20261128T070000Z"  # lookback 1h
    assert seen == ["2026-11-28T05:00:00Z"]
    assert (c["skipped_overlap"], c["updated"], c["inserted"], c["out_of_window"]) == (1, 1, 1, 1)
    ops = {(r["id"], r["_due_op"]) for r in data_rows(root)}
    assert {(2, "update"), (3, "insert")} <= ops
    state, _ = lake(root).read_json(StreamLayout("demo", "items").state(None))
    assert state["watermark"] == "2026-11-28T07:00:00Z" and state["next_seq"] == 3


def test_rerun_of_same_window_is_not_empty_R1_01(make_project: Any) -> None:
    """Re-running a window must re-land its records, not treat its own previous output as duplicates."""
    root = make_project(PROJECT, {"demo.yaml": source(INCR)})
    api = lambda r: httpx.Response(200, json=[{"id": 1, "updated": "2026-11-28T05:00:00Z"}])  # noqa: E731
    first = run(root, api, now=T0)
    s, L = lake(root), StreamLayout("demo", "items")
    state, version = s.read_json(L.state(None))
    del state["watermark"]  # simulate a backfill/rerun of the very same window
    s.put_if_match(L.state(None), state, version)
    second = run(root, api, now=T0)
    assert second.units[0].window == first.units[0].window
    assert second.units[0].counts["written"] == 1 and second.units[0].superseded == first.units[0].attempt
    assert len(data_rows(root)) == 1


def test_up_to_date_and_dry_run(make_project: Any) -> None:
    root = make_project(PROJECT, {"demo.yaml": source(INCR.replace("lookback: 1h", "lookback: 0s"))})
    api = lambda r: httpx.Response(200, json=[])  # noqa: E731
    assert run(root, api, now=T0, dry_run=True).units[0].status == "planned"
    run(root, api, now=T0)
    assert run(root, api, now=T0).units[0].status == "up_to_date"


def test_int_cursor_watermark_is_max_seen(make_project: Any) -> None:
    root = make_project(PROJECT, {"demo.yaml": source(
        "request: { path: /x }\nprimary_key: id\nincremental: { cursor_field: id, cursor_type: int, param: after, start: '0' }")})  # fmt: skip
    run(root, lambda r: httpx.Response(200, json=[{"id": 5}, {"id": 9}]))
    state, _ = lake(root).read_json(StreamLayout("demo", "items").state(None))
    assert state["watermark"] == 9


# ---------------------------------------------------------------- record handling


def test_rejects_dedup_and_pii(make_project: Any) -> None:
    root = make_project(PROJECT, {"demo.yaml": source(
        INCR + "\npii: { fields: { user.email: hash, card: mask, secret: drop, note: allow } }"
        "\nintegrity: { max_rejected_ratio: { value: 0.9 } }")})  # fmt: skip
    rows = [
        {"id": 1, "updated": "2026-11-28T05:00:00Z", "user": {"email": "a@b.co"}, "card": "4111111111111111",
         "secret": "s", "note": "n"},
        {"id": 1, "updated": "2026-11-28T05:00:00Z", "user": {"email": "a@b.co"}, "card": "4111111111111111",
         "secret": "s", "note": "n"},                      # exact duplicate in the same attempt → deduped
        {"updated": "2026-11-28T05:00:00Z"},               # no primary key → rejected
        {"id": 3, "updated": "not a date"},                # bad cursor → rejected
        {"id": 4},                                         # missing cursor → rejected
    ]  # fmt: skip
    result = run(root, lambda r: httpx.Response(200, json=rows), now=T0)
    c = result.units[0].counts
    assert (c["written"], c["deduped"], c["rejected"]) == (1, 1, 3)
    landed = data_rows(root)[0]
    assert landed["user"]["email"] != "a@b.co" and len(landed["user"]["email"]) == 64
    assert landed["card"] == "************1111" and "secret" not in landed and landed["note"] == "n"
    rejected = [json.loads(line) for f in (root / "lake" / "demo" / "items" / "_rejected").rglob("part-*")
                for line in gzip.decompress(f.read_bytes()).decode().splitlines()]  # fmt: skip
    reasons = {r["_due_reject_reason"] for r in rejected}
    assert "missing primary key" in reasons and "cursor 'updated': missing cursor" in reasons
    assert any(r.startswith("cursor 'updated': Invalid isoformat") for r in reasons)


def test_pii_policy_and_record_helpers() -> None:
    policy = PiiPolicy({"a": "mask", "b.c": "hash", "missing.x": "drop", "n": "hash"}, salt="s")
    out = policy.apply({"a": "ab", "b": {"c": "v"}, "n": None})
    assert out["a"] == "**" and len(out["b"]["c"]) == 64 and out["n"] is None
    assert get_path({"a": {"b": 1}}, "a.b") == 1
    assert record_key({"a": 1, "b": 2}, ["a", "b"]) == "[1, 2]" and record_key({"a": 1}, None) is None
    assert parse_cursor(1767225600000, "epoch_ms") == datetime(2026, 1, 1, tzinfo=UTC)
    assert parse_cursor("7", "int") == 7
    with pytest.raises(ValueError):
        parse_cursor(None, "iso8601")
    assert (
        in_window(5, Window(1, None)) and not in_window(0, Window(1, None)) and in_window("x", Window(1, 2))
    )


# ---------------------------------------------------------------- failures, limits, recovery, locks


def test_http_failure_commits_nothing(make_project: Any) -> None:
    root = make_project(PROJECT, {"demo.yaml": source(INCR)})
    result = run(root, lambda r: httpx.Response(404, text="gone"), now=T0)
    assert (
        result.units[0].status == "failed"
        and "HTTP 404" in (result.units[0].error or "")
        and result.exit_code == 1
    )
    s, L = lake(root), StreamLayout("demo", "items")
    assert s.read_json(L.state(None))[0] is None and not s.exists(L.lock)  # no state, lock released


def test_limit_commits_nothing_and_exit_3(make_project: Any) -> None:
    root = make_project(
        PROJECT, {"demo.yaml": source("request: { path: /x }\nprimary_key: id\nlimits: { max_records: 1 }")}
    )
    result = run(root, lambda r: httpx.Response(200, json=[{"id": 1}, {"id": 2}]))
    assert result.units[0].status == "limit" and result.exit_code == 3
    assert not (root / "lake" / "demo" / "items" / "data").exists()


def test_recovery_removes_orphans_and_rolls_state_forward(make_project: Any) -> None:
    root = make_project(PROJECT, {"demo.yaml": source("request: { path: /x }\nprimary_key: id")})
    first = run(root, lambda r: httpx.Response(200, json=[{"id": 1}]))
    s, L = lake(root), StreamLayout("demo", "items")
    s.put_if_absent(L.manifest("ORPHAN"), {"status": "staged"})
    s.path(L.staging("ORPHAN")).mkdir(parents=True)
    _, version = s.read_json(L.state(None))
    s.put_if_match(
        L.state(None), {"format": 1, "next_seq": 1, "windows": {}}, version
    )  # crash before state write
    notes, resumable = recover(s, L)
    assert resumable == {}
    assert any("removed unfinished attempt ORPHAN" in n for n in notes)
    assert any("rolled state forward" in n for n in notes)
    assert not s.exists(L.manifest("ORPHAN"))
    rolled, _ = s.read_json(L.state(None))
    assert rolled["windows"][first.units[0].window]["attempt"] == first.units[0].attempt


def test_recovery_on_a_store_with_real_folders() -> None:
    """Found on real ADLS Gen2: deleting a tree's files left its folders. Every later run then
    "removed" each old staging folder again, and rolled back a *superseded* attempt, deleting its
    manifest (run history). The in-memory filesystem keeps explicit folders the same way."""
    import uuid

    from due.lake.store import FsspecStore

    url = f"memory://real-folders-{uuid.uuid4().hex}"
    s, L = FsspecStore(url), StreamLayout("demo", "items")
    window = {"id": "full@2026-12-02"}
    pointer = {"attempt": "NEW", "window": window["id"], "path": "demo/items/data/att=NEW"}
    s.put_if_absent(L.pointer(None, window["id"]), pointer)
    s.put_if_absent(L.manifest("OLD"), {"status": "superseded", "window": window, "path": "x/att=OLD"})
    s.fs.makedirs(s._p(L.staging("OLD")), exist_ok=True)  # an emptied folder outliving its files
    s.fs.makedirs(s._p(L.staging("PRUNED")), exist_ok=True)  # its manifest pruned long ago
    s.write_bytes(f"{L.staging('TREE')}/a/part-00000.ndjson", b"{}")
    s.remove_tree(L.staging("TREE"))
    assert "TREE" not in s.list_dir(f"{L.meta}/staging")  # the folder goes with its files

    notes, _ = recover(s, L)
    assert notes == []  # neither leftover is reported as a crashed attempt
    assert s.read_json(L.manifest("OLD"))[0]["status"] == "superseded"  # history kept
    assert s.list_dir(f"{L.meta}/staging") == []  # and the leftovers are gone for good
    assert recover(s, L)[0] == []


def test_lock_skip_wait_stale_and_renew(tmp_path: Path) -> None:
    store, clock = LocalStore(tmp_path), FakeClock()
    a = LeaseLock(store, "s/_due/lock.json", "run-a", timedelta(minutes=15), clock)
    b = LeaseLock(store, "s/_due/lock.json", "run-b", timedelta(minutes=15), clock)
    assert a.try_acquire() and not b.try_acquire()
    with pytest.raises(LockHeld, match="skipping"):
        asyncio.run(b.acquire("skip", timedelta(minutes=1), timedelta(seconds=5)))
    with pytest.raises(LockHeld, match="still locked"):
        asyncio.run(b.acquire("wait", timedelta(seconds=10), timedelta(seconds=5)))
    a.renew()
    clock.advance(16 * 60)  # lease expired
    assert b.try_acquire() and b.stale_taken
    with pytest.raises(LockHeld, match="lost the stream lock"):
        a.renew()
    a.release()  # not the owner: no-op
    assert store.exists("s/_due/lock.json")
    b.release()
    assert not store.exists("s/_due/lock.json")


def test_locked_stream_is_skipped(make_project: Any) -> None:
    root = make_project(PROJECT, {"demo.yaml": source("request: { path: /x }")})
    s, L = lake(root), StreamLayout("demo", "items")
    s.put_if_absent(L.lock, {"run_id": "other", "owner": "x", "acquired_at": T0.isoformat(),
                             "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()})  # fmt: skip
    result = run(root, lambda r: httpx.Response(200, json=[]))
    assert result.units[0].status == "skipped" and result.exit_code == 0


# ---------------------------------------------------------------- children, selection, config


def test_child_stream_reads_parent_committed_output(make_project: Any) -> None:
    child = ("  details:\n    request: { path: '/d/{{ parent.id }}' }\n    records: '$'\n    primary_key: id\n"
             "    parent: { stream: items, key: id }\n")  # fmt: skip
    root = make_project(PROJECT, {"demo.yaml": source("request: { path: /ids }\nrecords: '$'\nscalar_field: id\nprimary_key: id",
                                                      extra_streams=child)})  # fmt: skip

    def h(r: httpx.Request) -> httpx.Response:
        if r.url.path == "/ids":
            return httpx.Response(200, json=[10, 20])
        return httpx.Response(200, json={"id": int(r.url.path.rsplit("/", 1)[-1]), "t": "x"})

    result = run(root, h, selection=["demo.details", "demo.items"])
    assert [u.stream for u in result.units] == ["items", "details"]  # parent ordered first
    assert sorted(r["id"] for r in data_rows(root, "details")) == [10, 20]


def test_selection_errors_and_missing_extras(make_project: Any, tmp_path: Path) -> None:
    root = make_project(PROJECT, {"demo.yaml": source("request: { path: /x }")})
    with pytest.raises(ConfigError, match="unknown source"):
        run(root, lambda r: httpx.Response(200), selection=["nope"])
    with pytest.raises(ConfigError, match="unknown stream"):
        run(root, lambda r: httpx.Response(200), selection=["demo.nope"])
    import importlib.util

    if importlib.util.find_spec("s3fs") is None:
        from due.errors import MissingExtra
        from due.lake.store import open_store

        with pytest.raises(MissingExtra, match=r"due-extractor\[s3\]"):
            open_store("s3://bucket/raw", tmp_path)
    with pytest.raises(ConfigError, match="not a local lake"):
        lake_root("memory://x", tmp_path)


def test_matrix_from_partitions_and_delete_snapshots(make_project: Any) -> None:
    extra = "  other:\n    request: { path: '/o/{{ partition.id }}' }\n    matrix_from: { stream: items, field: id }\n"
    body = "request: { path: /x }\nprimary_key: id\ndeletes: { every: 7d }"
    root = make_project(PROJECT, {"demo.yaml": source(body, extra_streams=extra)})

    def h(r: httpx.Request) -> httpx.Response:
        if r.url.path == "/x":
            return httpx.Response(200, json=[{"id": 1}, {"id": 2}])
        return httpx.Response(200, json=[{"from": r.url.path}])

    result = run(root, h, selection=["demo.other", "demo.items"])
    by = {(u.stream, u.partition, u.kind): u for u in result.units}
    assert result.exit_code == 0
    assert {("other", "id=1", "full"), ("other", "id=2", "full")} <= set(by)  # partitions from items' data
    assert by[("items", None, "snapshot")].counts["deleted"] == 0  # first snapshot only records the keys
    # a week later item 2 is gone: the snapshot lands a tombstone for it
    later = run(
        root,
        lambda r: httpx.Response(200, json=[{"id": 1}]),
        now=T0 + timedelta(days=8),
        selection=["demo.items"],
    )
    snap = next(u for u in later.units if u.kind == "snapshot")
    assert snap.counts["deleted"] == 1
    tombs = [r for r in data_rows(root) if r.get("_due_op") == "delete"]
    assert [(t["id"], t["_due_window"].startswith("snapshot@")) for t in tombs] == [(2, True)]


def test_matrix_from_without_feeder_data_fails_clearly(make_project: Any) -> None:
    extra = "  other:\n    request: { path: /o }\n    matrix_from: { stream: items, field: id }\n"
    root = make_project(
        PROJECT, {"demo.yaml": source("request: { path: /x }\nprimary_key: id", extra_streams=extra)}
    )
    result = run(root, lambda r: httpx.Response(200, json=[]), selection=["demo.other"])
    assert result.units[0].status == "failed" and "no committed data yet" in (result.units[0].error or "")


# ---------------------------------------------------------------- building blocks


def test_writer_keyindex_ulid_layout(tmp_path: Path) -> None:
    dest = m.Destination(url="file://x", format="ndjson", compression="gzip", part_max_records=10,
                         part_max_bytes=40, supersede_order="gap_first", metadata_prefix="_due_", storage_options={})  # fmt: skip
    w = PartWriter(tmp_path / "p", dest)
    for i in range(3):
        w.write({"i": i, "pad": "x" * 20})
    assert w.rows == 3 and len(w.close()) == 2  # rolled over once the 40-byte budget was reached
    store = LocalStore(tmp_path)
    idx = KeyIndex.load(store, "k/recent.ndjson.gz", seq=1)
    idx.remember("a", "h1", "2026-01-01T00:00:00Z")
    idx.save(keep_from=None)
    idx2 = KeyIndex.load(store, "k/recent.ndjson.gz", seq=2)
    assert (idx2.classify("a", "h1"), idx2.classify("a", "h2"), idx2.classify("b", "h1")) == (
        "skip",
        "update",
        "insert",
    )
    same = KeyIndex.load(store, "k/recent.ndjson.gz", seq=1)
    assert same.classify("a", "h1") == "insert" and len(same) == 0  # own window ignored (R1-01)
    idx2.save(keep_from="2027-01-01T00:00:00Z")  # prunes rows older than the overlap
    assert len(KeyIndex.load(store, "k/recent.ndjson.gz", seq=9)) == 0
    u = new_ulid()
    assert len(u) == 26 and u.isalnum() and new_ulid(0)[:10] == "0000000000"
    assert _safe("full@2026-11-28T06") == "full_at_2026-11-28T06"


# ---------------------------------------------------------------- CLI


def test_cli_run_and_unlock(make_project: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    root = make_project(PROJECT, {"demo.yaml": source("request: { path: /x }\nprimary_key: id")})
    import due.run.runner as runner_mod

    real = runner_mod.run_project

    async def fake(project: Any, selection: Any, **kw: Any) -> RunResult:
        return await real(
            project,
            selection,
            env={},
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[{"id": 1}])),
            **kw,
        )

    monkeypatch.setattr(runner_mod, "run_project", fake)
    cli = CliRunner()
    from due.cli import main as cli_main

    monkeypatch.setattr(cli_main.out, "width", 200)
    ok = cli.invoke(app, ["run", "-C", str(root)])
    assert ok.exit_code == 0 and "committed" in ok.stdout
    dry = cli.invoke(app, ["run", "demo.items", "-C", str(root), "--dry-run"])
    assert dry.exit_code == 0 and "planned" in dry.stdout
    s, L = lake(root), StreamLayout("demo", "items")
    assert "is not locked" in cli.invoke(app, ["unlock", "demo.items", "-C", str(root)]).stdout
    s.put_if_absent(L.lock, {"run_id": "dead", "owner": "x", "expires_at": "2099-01-01T00:00:00+00:00"})
    released = cli.invoke(app, ["unlock", "demo.items", "-C", str(root), "--yes"])
    assert released.exit_code == 0 and not s.exists(L.lock)
    s.put_if_absent(L.lock, {"run_id": "dead", "owner": "x", "expires_at": "2099-01-01T00:00:00+00:00"})
    declined = cli.invoke(app, ["unlock", "demo.items", "-C", str(root)], input="n\n")
    assert declined.exit_code == 1 and s.exists(L.lock)
    assert cli.invoke(app, ["unlock", "demo.nope", "-C", str(root)]).exit_code != 0


def test_a_large_lookback_index_warns_once_with_advice(make_project: Any) -> None:
    """LLD §4.4: above engine.keyindex_max_rows the run still works (the index spills) but warns."""
    root = make_project(PROJECT + "engine: { keyindex_max_rows: 2 }\n", {"demo.yaml": source(INCR)})
    rows = [{"id": i, "updated": "2026-11-28T05:30:00Z"} for i in range(3)]
    first = run(root, lambda r: httpx.Response(200, json=rows), now=T0)
    assert first.units[0].status == "committed" and not first.warnings  # nothing indexed yet
    second = run(root, lambda r: httpx.Response(200, json=rows), now=T0 + timedelta(hours=1))
    assert second.units[0].status == "committed" and second.units[0].counts["skipped_overlap"] == 3
    advice = [w for w in second.warnings if "keyindex_max_rows" in w]
    assert advice == [
        "demo.items: the lookback key index holds 3 keys, above engine.keyindex_max_rows (2); "
        "a shorter incremental.lookback (now 1h) keeps it smaller and faster"
    ]
