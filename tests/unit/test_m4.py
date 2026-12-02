"""M4: object-store lakes, formats, resume (G6), crash-at-every-commit-step (G1–G7), commands."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from due.cli import main as cli_main
from due.cli.main import app
from due.http import FakeClock
from due.lake.layout import StreamLayout
from due.lake.store import FsspecStore, LocalStore, Store, open_store
from due.run.prune import prune
from due.run.runner import FaultInjected, RunResult, project_store, read_records, run_project
from due.sources.window import Window
from due.spec import models as m
from due.spec.loader import load_project

Handler = Callable[[httpx.Request], httpx.Response]
T0 = datetime(2026, 11, 28, 6, 0, tzinfo=UTC)
L = StreamLayout("demo", "items")


def project_yaml(url: str = "file://./lake", extra: str = "") -> str:
    return (f"spec_version: 1\nname: t\npii: {{ detect: [] }}\ndestination: {{ url: '{url}' }}\n"
            f"run: {{ lock: {{ mode: wait, ttl: 1m, wait_timeout: 0s }} }}\n{extra}")  # fmt: skip


def source(body: str, extra: str = "") -> str:
    lines = "".join(f"    {line}\n" for line in body.strip().splitlines())
    return f"spec_version: 1\nsource: {{ name: demo, base_url: https://api.test }}\nstreams:\n  items:\n{lines}{extra}"


def run(root: Path, handler: Handler, clock: FakeClock, **kw: Any) -> RunResult:
    project = load_project(root, env={})
    return asyncio.run(
        run_project(project, env={}, transport=httpx.MockTransport(handler), clock=clock, **kw)
    )


def store_of(root: Path) -> Store:
    return open_store(load_project(root, env={}).project.destination.url, root)


def readable(store: Store, window_prefix: str = "") -> list[str]:
    """Part files a reader listing data/ would see."""
    return [f for f in store.list_files(f"{L.base}/data") if window_prefix in f and "/part-" in f]


def rows(store: Store) -> list[dict[str, Any]]:
    return read_records(store, readable(store))


# ---------------------------------------------------------------- object-store backend (memory://)


def test_memory_object_store_end_to_end(make_project: Any) -> None:
    url = f"memory://due-test-{uuid.uuid4().hex}/raw"
    root = make_project(project_yaml(url), {"demo.yaml": source("request: { path: /x }\nprimary_key: id")})
    clock = FakeClock()
    first = run(root, lambda r: httpx.Response(200, json=[{"id": 1}, {"id": 2}]), clock, now=T0)
    assert first.units[0].status == "committed" and first.lake == url
    s = store_of(root)
    assert isinstance(s, FsspecStore) and len(rows(s)) == 2
    second = run(root, lambda r: httpx.Response(200, json=[{"id": 3}]), clock, now=T0)
    assert second.units[0].superseded == first.units[0].attempt
    assert [r["id"] for r in rows(s)] == [3]  # copy+delete publish: only the current attempt readable
    assert s.list_files(f"{L.meta}/staging") == []
    with pytest.raises(Exception, match="already exists"):
        s.put_if_absent(L.lock, {"x": 1}) if s.exists(L.lock) else (
            s.put_if_absent("x.json", {}),
            s.put_if_absent("x.json", {}),
        )


def test_store_basics_both_backends(tmp_path: Path) -> None:
    for s in (LocalStore(tmp_path), FsspecStore(f"memory://basics-{uuid.uuid4().hex}")):
        assert s.read_bytes("nope") is None and s.read_json("nope") == (None, "")
        v = s.put_if_absent("a/b.json", {"n": 1})
        assert s.put_if_match("a/b.json", {"n": 2}, v) and s.read_json("a/b.json")[0] == {"n": 2}
        from due.errors import CommitConflict

        with pytest.raises(CommitConflict):
            s.put_if_match("a/b.json", {"n": 3}, v)
        s.write_bytes("t/x/1.txt", b"1")
        s.write_bytes("t/x/2.txt", b"2")
        assert s.list_files("t") == ["t/x/1.txt", "t/x/2.txt"] and s.list_dir("t") == ["x"]
        s.move_tree("t/x", "u/y")
        assert s.list_files("u") == ["u/y/1.txt", "u/y/2.txt"] and s.list_files("t") == []
        local = tmp_path / "up.bin"
        local.write_bytes(b"z")
        s.upload(local, "up/z.bin")
        assert s.read_bytes("up/z.bin") == b"z" and s.exists("up/z.bin")
        s.remove_tree("u")
        s.delete("up/z.bin")
        assert s.list_files("u") == [] and not s.exists("up/z.bin")
        assert s.describe("k").endswith("/k")


def test_object_store_create_is_a_server_side_conditional_create() -> None:
    """put_if_absent must be one conditional write (fsspec mode="create"), never exists-then-write.

    Found on real ADLS: with an exists-check first, up to 8 of 8 racing processes took the same lock.
    The fake store answers `exists` with False, like a racing writer that hasn't landed yet.
    """
    from due.errors import CommitConflict

    calls: list[dict[str, Any]] = []

    class RacingFS:
        def exists(self, path: str) -> bool:
            return False

        def pipe_file(self, path: str, data: bytes, **kw: Any) -> None:
            calls.append(kw)
            if kw.get("mode") == "create":
                raise FileExistsError(path)  # the object store refuses: another writer got there first

    s = FsspecStore(f"memory://race-{uuid.uuid4().hex}")
    for protocol in ("abfs", "gs", "s3"):
        s.fs, s.protocol = RacingFS(), protocol
        with pytest.raises(CommitConflict):
            s.put_if_absent("_due/lock.json", {"owner": "b"})
    assert calls == [{"mode": "create"}] * 3

    class OldS3(RacingFS):  # older s3fs/botocore: a bare OSError naming the 412
        def pipe_file(self, path: str, data: bytes, **kw: Any) -> None:
            raise OSError("An error occurred (PreconditionFailed) when calling the PutObject operation")

    s.fs, s.protocol = OldS3(), "s3"
    with pytest.raises(CommitConflict):
        s.put_if_absent("_due/lock.json", {"owner": "b"})


# ---------------------------------------------------------------- formats end to end


@pytest.mark.parametrize(
    ("fmt", "comp"), [("parquet", "snappy"), ("csv", "gzip"), ("avro", "zstd"), ("ndjson", "zstd")]
)
def test_formats_end_to_end(make_project: Any, fmt: str, comp: str) -> None:
    body = f"request: {{ path: /x }}\nprimary_key: id\ndestination: {{ format: {fmt}, compression: {comp} }}"
    root = make_project(project_yaml(), {"demo.yaml": source(body)})
    data = [{"id": 1, "name": "a", "meta": {"k": 1}}, {"id": 2, "name": None, "meta": {"k": 2}}]
    result = run(root, lambda r: httpx.Response(200, json=data), FakeClock(), now=T0)
    assert result.units[0].status == "committed"
    s = store_of(root)
    files = readable(s)
    assert len(files) == 1 and files[0].endswith(
        {"parquet": ".parquet", "csv": ".csv.gz", "avro": ".avro", "ndjson": ".ndjson.zst"}[fmt]
    )
    back = rows(s)
    assert sorted(str(r["id"]) for r in back) == ["1", "2"] and all("_due_op" in r for r in back)
    manifest = s.read_json(L.manifest(result.units[0].attempt or ""))[0]
    assert manifest["fields"] and isinstance(manifest["coercions"], list)


def test_parquet_child_stream_reads_parent_back(make_project: Any) -> None:
    child = ("  details:\n    request: { path: '/d/{{ parent.id }}' }\n    records: '$'\n    primary_key: id\n"
             "    parent: { stream: items, key: id }\n")  # fmt: skip
    body = "request: { path: /ids }\nrecords: '$'\nscalar_field: id\nprimary_key: id\ndestination: { format: parquet }"
    root = make_project(project_yaml(), {"demo.yaml": source(body, child)})

    def h(r: httpx.Request) -> httpx.Response:
        if r.url.path == "/ids":
            return httpx.Response(200, json=[7, 8])
        return httpx.Response(200, json={"id": int(r.url.path.rsplit("/", 1)[-1])})

    result = run(root, h, FakeClock(), now=T0)
    assert [(u.stream, u.counts["written"]) for u in result.units] == [("items", 2), ("details", 2)]


# ---------------------------------------------------------------- resume (G6)

PAGED = ("request: { path: /x }\nprimary_key: id\npaginate: { type: page_number, size: 2 }\n"
         "destination: { part_max_records: 2, compression: none }")  # fmt: skip


def paged_api(calls: list[int]) -> Handler:
    def h(r: httpx.Request) -> httpx.Response:
        page = int(r.url.params["page"])
        calls.append(page)
        data = [{"id": page * 10 + i} for i in range(2)] if page <= 3 else [{"id": 99}]
        return httpx.Response(200, json=data)

    return h


def test_resume_after_crash_continues_from_checkpoint(
    make_project: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_project(project_yaml(), {"demo.yaml": source(PAGED)})
    clock = FakeClock()
    calls: list[int] = []
    monkeypatch.setenv("DUE_TESTING", "1")
    monkeypatch.setenv("DUE_FAULTS", "after_checkpoint")
    with pytest.raises(FaultInjected):
        run(root, paged_api(calls), clock, now=T0)
    assert calls == [1]  # crashed right after checkpointing page 1
    s = store_of(root)
    staged = s.list_dir(f"{L.meta}/staging")
    assert len(staged) == 1 and readable(s) == []  # G1: nothing readable yet
    monkeypatch.delenv("DUE_FAULTS")
    clock.advance(120)  # the crashed run's lease expires
    resumed_calls: list[int] = []
    result = run(root, paged_api(resumed_calls), clock, now=T0)
    unit = result.units[0]
    assert unit.resumed and unit.attempt == staged[0]
    assert resumed_calls[0] == 2  # continued at page 2, page 1 not re-fetched (G6)
    ids = sorted(r["id"] for r in rows(s))
    assert ids == [10, 11, 20, 21, 30, 31, 99] and len(ids) == len(set(ids))  # every record exactly once


def test_resume_discarded_when_spec_changes(make_project: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    root = make_project(project_yaml(), {"demo.yaml": source(PAGED)})
    clock = FakeClock()
    monkeypatch.setenv("DUE_TESTING", "1")
    monkeypatch.setenv("DUE_FAULTS", "after_checkpoint")
    with pytest.raises(FaultInjected):
        run(root, paged_api([]), clock, now=T0)
    monkeypatch.delenv("DUE_FAULTS")
    (root / "sources" / "demo.yaml").write_text(
        source(PAGED.replace("size: 2", "size: 2, size_param: n")), encoding="utf-8"
    )
    clock.advance(120)
    result = run(root, paged_api([]), clock, now=T0)
    assert not result.units[0].resumed and any("discarded unfinished attempt" in w for w in result.warnings)


# ---------------------------------------------------------------- crash at every commit step (G1–G3, G7)

POINTS = ["after_manifest_staged", "after_trash", "after_publish", "after_pointer", "after_manifest_committed",
          "after_keyindex", "after_state"]  # fmt: skip


@pytest.mark.parametrize("point", POINTS)
def test_crash_at_every_commit_step_full_refresh(
    make_project: Any, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    root = make_project(project_yaml(), {"demo.yaml": source("request: { path: /x }\nprimary_key: id")})
    clock = FakeClock()
    run(root, lambda r: httpx.Response(200, json=[{"id": 1, "v": "old"}]), clock, now=T0)
    s = store_of(root)
    monkeypatch.setenv("DUE_TESTING", "1")
    monkeypatch.setenv("DUE_FAULTS", point)
    new = lambda r: httpx.Response(200, json=[{"id": 1, "v": "new"}, {"id": 2, "v": "new"}])  # noqa: E731
    with pytest.raises(FaultInjected):
        run(root, new, clock, now=T0)
    # G1: whatever a file-listing reader sees is ONE complete attempt (old, new) or a brief gap
    attempts = {f.split("/att=")[1].split("/")[0] for f in readable(s)}
    assert len(attempts) <= 1
    monkeypatch.delenv("DUE_FAULTS")
    clock.advance(120)  # lease of the crashed run expires (G7: the next run takes it over)
    result = run(root, new, clock, now=T0)
    assert result.exit_code == 0
    # G2: exactly one readable attempt for the window, with the latest data, no duplicates
    final = rows(s)
    assert sorted((r["id"], r["v"]) for r in final) == [(1, "new"), (2, "new")]
    assert len({f.split("/att=")[1].split("/")[0] for f in readable(s)}) == 1
    # G3: state agrees with the pointer; nothing left in staging; the lock is released
    win = result.units[0].window
    pointer = s.read_json(L.pointer(None, win))[0]
    state = s.read_json(L.state(None))[0]
    assert state["windows"][win]["attempt"] == pointer["attempt"]
    assert s.list_dir(f"{L.meta}/staging") == [] and not s.exists(L.lock)


INCR = ("request: { path: /x }\nprimary_key: id\n"
        "incremental: { cursor_field: t, param: since, start: '2026-11-28T00:00:00Z', lookback: 0s, safety_lag: 0s }")  # fmt: skip


@pytest.mark.parametrize("point", ["after_publish", "after_pointer", "after_keyindex"])
def test_crash_incremental_state_never_ahead_and_no_gap(make_project: Any, monkeypatch: pytest.MonkeyPatch,
                                                         point: str) -> None:  # fmt: skip
    root = make_project(project_yaml(), {"demo.yaml": source(INCR)})
    clock = FakeClock()
    api = lambda r: httpx.Response(200, json=[{"id": 1, "t": "2026-11-28T05:00:00Z"}])  # noqa: E731
    monkeypatch.setenv("DUE_TESTING", "1")
    monkeypatch.setenv("DUE_FAULTS", point)
    with pytest.raises(FaultInjected):
        run(root, api, clock, now=T0)
    monkeypatch.delenv("DUE_FAULTS")
    clock.advance(120)
    s = store_of(root)
    result = run(root, api, clock, now=T0)
    state = s.read_json(L.state(None))[0]
    assert state["watermark"] == "2026-11-28T06:00:00Z"
    ids = [r["id"] for r in rows(s)]
    assert ids == [1]  # landed exactly once whether the crash came before or after the pointer
    assert result.units[0].status in ("committed", "up_to_date")


# ---------------------------------------------------------------- backfill, retry, state, prune


def test_backfill_replaces_windows_without_moving_watermark_back(make_project: Any) -> None:
    root = make_project(
        project_yaml(), {"demo.yaml": source(INCR.replace("lookback: 0s", "lookback: 0s, window_size: 1d"))}
    )
    clock = FakeClock()
    seen: list[str] = []

    def api(r: httpx.Request) -> httpx.Response:
        seen.append(r.url.params["since"])
        return httpx.Response(200, json=[{"id": len(seen), "t": r.url.params["since"]}])

    run(root, api, clock, now=T0)
    s = store_of(root)
    mark = s.read_json(L.state(None))[0]["watermark"]
    windows = {("demo", "items"): [Window(datetime(2026, 11, 20, tzinfo=UTC), datetime(2026, 11, 21, tzinfo=UTC), "explicit"),
                                   Window(datetime(2026, 11, 21, tzinfo=UTC), datetime(2026, 11, 22, tzinfo=UTC), "explicit")]}  # fmt: skip
    back = run(root, api, clock, now=T0, windows=windows)
    assert [u.window for u in back.units] == [
        "20261120T000000Z_20261121T000000Z",
        "20261121T000000Z_20261122T000000Z",
    ]
    assert s.read_json(L.state(None))[0]["watermark"] == mark  # never moves backwards


def test_retry_reruns_failed_units_with_frozen_window(make_project: Any) -> None:
    root = make_project(project_yaml(), {"demo.yaml": source(INCR)})
    clock = FakeClock()
    failed = run(root, lambda r: httpx.Response(500, text="boom"), clock, now=T0)
    assert failed.units[0].status == "failed"
    retried = run(root, lambda r: httpx.Response(200, json=[{"id": 5, "t": "2026-11-28T01:00:00Z"}]), clock,
                  now=T0 + timedelta(hours=3), retry_of=failed.run_id)  # fmt: skip
    assert retried.units[0].window == failed.units[0].window and retried.units[0].status == "committed"
    from due.errors import ConfigError

    with pytest.raises(ConfigError, match="no failed units"):
        run(root, lambda r: httpx.Response(200, json=[]), clock, retry_of=retried.run_id)
    with pytest.raises(ConfigError, match="no run summary"):
        run(root, lambda r: httpx.Response(200, json=[]), clock, retry_of="NOPE")


def test_prune_respects_retention_and_current_attempts(make_project: Any) -> None:
    root = make_project(project_yaml(extra="retention: { keep_runs: 1 }\n"),
                        {"demo.yaml": source("request: { path: /x }\nprimary_key: id")})  # fmt: skip
    clock = FakeClock()
    for v in ("a", "b", "c"):
        run(root, lambda r, v=v: httpx.Response(200, json=[{"id": 1, "v": v}]), clock, now=T0)
    s = store_of(root)
    assert len(s.list_dir(f"{L.meta}/trash")) == 2
    retention = load_project(root, env={}).project.retention
    preview = prune(s, [L], retention, dry_run=True)
    assert len(preview.removed_attempts) == 1 and len(s.list_dir(f"{L.meta}/trash")) == 2
    report = prune(s, [L], retention)  # keep_runs: 1 keeps the newest superseded attempt
    assert len(report.removed_attempts) == 1 and len(s.list_dir(f"{L.meta}/trash")) == 1
    assert [r["v"] for r in rows(s)] == ["c"] and report.kept_current == 1
    old_runs = prune(
        s, [L], m.Retention(keep_days=1, keep_runs=None), now=datetime.now(UTC) + timedelta(days=3)
    )
    assert len(old_runs.removed_runs) == 3
    assert prune(s, [L], m.Retention(keep_days=None, keep_runs=None)).removed_attempts == []


def test_cli_backfill_retry_state_prune(make_project: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    root = make_project(project_yaml(extra="retention: { keep_runs: 1 }\n"), {"demo.yaml": source(INCR)})
    import due.run.runner as runner_mod

    real = runner_mod.run_project
    api = httpx.MockTransport(lambda r: httpx.Response(200, json=[{"id": 1, "t": "2026-11-20T01:00:00Z"}]))

    async def fake(project: Any, selection: Any = None, **kw: Any) -> RunResult:
        return await real(project, selection, env={}, transport=api, **kw)

    monkeypatch.setattr(runner_mod, "run_project", fake)
    monkeypatch.setattr(cli_main.out, "width", 220)
    cli = CliRunner()
    ok = cli.invoke(
        app, ["backfill", "demo.items", "--from", "2026-11-20", "--to", "2026-11-21", "-C", str(root)]
    )
    assert ok.exit_code == 0 and "20261120T000000Z_20261121T000000Z" in ok.stdout, ok.stdout
    # CliRunner calls the app directly; `due.cli.main.run` maps these config errors to exit code 2
    bad = cli.invoke(
        app, ["backfill", "demo.items", "--from", "2026-11-21", "--to", "2026-11-20", "-C", str(root)]
    )
    assert isinstance(bad.exception, cli_main.ConfigError_) and "earlier" in str(bad.exception)
    shown = cli.invoke(app, ["state", "show", "demo.items", "-C", str(root)])
    assert shown.exit_code == 0 and "next_seq" in shown.stdout
    assert isinstance(
        cli.invoke(app, ["state", "bogus", "demo.items", "-C", str(root)]).exception, cli_main.ConfigError_
    )
    reset = cli.invoke(app, ["state", "reset", "demo.items", "-C", str(root), "--yes"])
    assert reset.exit_code == 0 and "reset 1 partition" in reset.stdout
    assert "no saved state" in cli.invoke(app, ["state", "show", "demo.items", "-C", str(root)]).stdout
    pr = cli.invoke(app, ["prune", "-C", str(root), "--dry-run"])
    assert pr.exit_code == 0 and "would remove" in pr.stdout
    summary_runs = [n for n in store_of(root).list_dir("_due/runs") if n.endswith(".json")]
    retry = cli.invoke(app, ["retry", summary_runs[0].removesuffix(".json"), "-C", str(root)])
    assert retry.exit_code != 0 and "no failed units" in str(retry.exception)


def test_avro_zstd_needs_the_zstd_backport_before_python_314(monkeypatch: pytest.MonkeyPatch) -> None:
    import due.lake.writer as writer_mod
    from due.errors import MissingExtra

    monkeypatch.setattr(writer_mod, "_AVRO_ZSTD", "no_such_pkg.zstd")  # parent package missing
    dest: Any = SimpleNamespace(format="avro", compression="zstd")
    with pytest.raises(MissingExtra, match="zstd"):
        writer_mod.check_destination(dest)


# ---------------------------------------------------------------- destination placeholders and overrides


def _run_env(root: Path, env: dict[str, str], body: list[Any]) -> RunResult:
    project = load_project(root, env=env)
    api = httpx.MockTransport(lambda r: httpx.Response(200, json=body))
    return asyncio.run(run_project(project, env=env, transport=api, clock=FakeClock(), now=T0))


def test_destination_placeholders_are_resolved(make_project: Any) -> None:
    bucket = f"ph-{uuid.uuid4().hex}"
    yaml = project_yaml("memory://${LAKE_BUCKET}/raw").replace(
        "destination: { url: 'memory://${LAKE_BUCKET}/raw' }",
        "destination: { url: 'memory://${LAKE_BUCKET}/raw', storage_options: { tag: '${LAKE_TAG}' } }",
    )
    root = make_project(yaml, {"demo.yaml": source("request: { path: /x }\nprimary_key: id")})
    env = {"LAKE_BUCKET": bucket, "LAKE_TAG": "t-1"}
    result = _run_env(root, env, [{"id": 1}])
    assert result.units[0].status == "committed" and result.lake == f"memory://{bucket}/raw"
    s = project_store(load_project(root, env=env), env=env)
    assert isinstance(s, FsspecStore) and s.fs.storage_options.get("tag") == "t-1"
    assert len(rows(s)) == 1


def test_storage_open_errors_are_readable_and_redacted(
    make_project: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fsspec

    from due.errors import StorageError

    yaml = project_yaml("memory://b/raw").replace(
        "destination: { url: 'memory://b/raw' }",
        "destination: { url: 'memory://b/raw', storage_options: { token: '${LAKE_TOKEN}' } }",
    )
    root = make_project(yaml, {"demo.yaml": source("request: { path: /x }\nprimary_key: id")})

    def refuse(protocol: str, **options: Any) -> Any:
        raise ValueError(f"token {options['token']} is not valid")

    monkeypatch.setattr(fsspec, "filesystem", refuse)
    env = {"LAKE_TOKEN": "sekret-value-123"}
    with pytest.raises(StorageError) as caught:
        project_store(load_project(root, env=env), env=env)
    assert "could not open the memory:// lake" in str(caught.value)
    assert "sekret-value-123" not in str(caught.value)


def test_stream_level_destination_url_is_honoured(make_project: Any) -> None:
    main, other = f"memory://main-{uuid.uuid4().hex}", f"memory://other-{uuid.uuid4().hex}"
    body = f"request: {{ path: /x }}\nprimary_key: id\ndestination: {{ url: '{other}' }}"
    root = make_project(project_yaml(main), {"demo.yaml": source(body)})
    result = _run_env(root, {}, [{"id": 1}, {"id": 2}])
    assert result.units[0].status == "committed"
    assert len(rows(FsspecStore(other))) == 2  # the stream's own lake
    assert FsspecStore(main).list_files(f"{L.base}/data") == []
    assert (
        len([n for n in FsspecStore(main).list_dir("_due/runs") if n.endswith(".json")]) == 1
    )  # run summaries stay with the project


def test_backfill_inside_a_stored_window_lands_no_duplicates(make_project: Any) -> None:
    """Found on real GCS: a backfill over a range an earlier, wider window already stored (G2)."""
    root = make_project(project_yaml(), {"demo.yaml": source(INCR)})
    clock = FakeClock()
    a, b = {"id": 1, "t": "2026-11-28T01:30:00Z", "v": "a"}, {"id": 2, "t": "2026-11-28T04:00:00Z"}
    first = run(root, lambda r: httpx.Response(200, json=[a, b]), clock, now=T0)  # window 00:00 → 06:00
    assert first.units[0].counts["written"] == 2
    windows = {("demo", "items"): [Window(datetime(2026, 11, 28, 1, tzinfo=UTC), datetime(2026, 11, 28, 3, tzinfo=UTC), "explicit")]}  # fmt: skip
    c, a2 = {"id": 3, "t": "2026-11-28T02:00:00Z"}, {**a, "v": "a2"}
    back = run(root, lambda r: httpx.Response(200, json=[a, c]), clock, now=T0, windows=windows)
    assert back.units[0].counts["skipped_overlap"] == 1 and back.units[0].counts["written"] == 1
    s = store_of(root)
    assert sorted(r["id"] for r in rows(s)) == [1, 2, 3]  # a is not landed twice
    again = run(root, lambda r: httpx.Response(200, json=[a2, c]), clock, now=T0, windows=windows)
    unit = again.units[0]  # replaces its own window: c is re-landed (R1-01), a2 is a real change
    assert unit.superseded == back.units[0].attempt and unit.counts["written"] == 2
    ops = {(r["id"], r.get("v")): r["_due_op"] for r in rows(s)}
    assert ops == {(1, "a"): "insert", (2, None): "insert", (1, "a2"): "update", (3, None): "insert"}
