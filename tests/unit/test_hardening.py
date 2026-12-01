"""1.0 hardening: bounded memory (ADR-003 spill to SQLite), incremental dedup checkpoints, streamed writers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from due.http import FakeClock
from due.lake.keyindex import KeyIndex
from due.lake.store import LocalStore
from due.run.runner import FaultInjected
from due.run.spill import SpillMap
from tests.unit.test_m4 import PAGED, T0, L, project_yaml, rows, run, source, store_of

# ---------------------------------------------------------------- SpillMap


def test_spillmap_moves_to_sqlite_past_its_limit_and_keeps_every_answer(tmp_path: Path) -> None:
    seen = SpillMap(3, tmp_path, "seen", track_dirty=True)
    for i in range(3):
        seen.put(f"k{i}", ["h", i])
    assert not seen.spilled and not seen.path.exists()
    seen.put("k3", ["h", 3])  # one past the limit: everything moves to SQLite
    assert seen.spilled and seen.path.exists() and len(seen) == 4
    seen.put("k1", ["changed", 1])  # update after the spill: no new key
    seen.put("k4", ["h", None])
    assert len(seen) == 5
    assert seen.get("k1") == ["changed", 1] and seen.get("k4") == ["h", None] and seen.get("nope") is None
    assert dict(seen.items())["k0"] == ["h", 0] and len(dict(seen.items())) == 5
    assert set(seen.take_dirty()) == {"k0", "k1", "k2", "k3", "k4"} and seen.take_dirty() == {}
    seen.close()
    assert not seen.path.exists()


def test_spillmap_tracks_nothing_unless_asked(tmp_path: Path) -> None:
    seen = SpillMap(10, tmp_path, "seen")  # a stream that never checkpoints must not keep a second copy
    seen.put("a", 1)
    assert seen.take_dirty() == {}


def test_keyindex_lookup_spills_and_still_classifies(tmp_path: Path) -> None:
    store = LocalStore(tmp_path)
    first = KeyIndex.load(store, "k/recent.ndjson.gz", 1, SpillMap(2, tmp_path / "s1", "keyindex"))
    first.landed = {f"k{i}": (f"h{i}", f"2026-11-0{i + 1}") for i in range(5)}
    first.save(keep_from=None)
    lookup = SpillMap(2, tmp_path / "s2", "keyindex")
    later = KeyIndex.load(store, "k/recent.ndjson.gz", 2, lookup)
    assert lookup.spilled and len(later) == 5
    assert [later.classify("k0", "h0"), later.classify("k4", "zz"), later.classify("new", "h")] == [
        "skip",
        "update",
        "insert",
    ]
    later.landed = {"new": ("h", "2026-11-09")}
    later.save(keep_from="2026-11-03")  # prunes k0, k1 (older than the overlap), keeps the rest
    lookup.close()
    final = KeyIndex.load(store, "k/recent.ndjson.gz", 3)
    assert len(final) == 4 and final.classify("k1", "h1") == "insert"


# ---------------------------------------------------------------- dedup + resume across the spill limit


def dup_api(calls: list[int]) -> Any:
    """Page 2 repeats record 11 unchanged: deduplication must drop it, even after a resume."""

    def h(r: httpx.Request) -> httpx.Response:
        page = int(r.url.params["page"])
        calls.append(page)
        data = {1: [{"id": 10}, {"id": 11}], 2: [{"id": 11}, {"id": 20}], 3: [{"id": 30}, {"id": 31}]}
        return httpx.Response(200, json=data.get(page, [{"id": 99}]))

    return h


SPILL_EVERYTHING = "engine: { dedup_memory_records: 1, keyindex_memory_rows: 1 }\n"


def test_dedup_spilled_to_sqlite_drops_repeats(make_project: Any) -> None:
    root = make_project(project_yaml(extra=SPILL_EVERYTHING), {"demo.yaml": source(PAGED)})
    result = run(root, dup_api([]), FakeClock(), now=T0)
    unit = result.units[0]
    assert unit.status == "committed", unit.error
    assert unit.counts["deduped"] == 1 and unit.counts["written"] == 6
    assert sorted(r["id"] for r in rows(store_of(root))) == [10, 11, 20, 30, 31, 99]


@pytest.mark.parametrize("legacy", [False, True], ids=["segments", "0.9-seen.json"])
def test_resume_rebuilds_dedup_from_checkpoints(
    make_project: Any, monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    root = make_project(project_yaml(extra=SPILL_EVERYTHING), {"demo.yaml": source(PAGED)})
    clock = FakeClock()
    monkeypatch.setenv("DUE_TESTING", "1")
    monkeypatch.setenv("DUE_FAULTS", "after_checkpoint")
    with pytest.raises(FaultInjected):
        run(root, dup_api([]), clock, now=T0)
    s = store_of(root)
    (attempt,) = s.list_dir(f"{L.meta}/staging")
    staged = L.staging(attempt)
    assert s.exists(f"{staged}/seen-0.json")  # only the keys new since the last checkpoint
    if legacy:  # what 0.9 left behind: one seen.json and no segment list
        s.write_bytes(f"{staged}/seen.json", s.read_bytes(f"{staged}/seen-0.json") or b"")
        s.delete(f"{staged}/seen-0.json")
        manifest = s.read_json(L.manifest(attempt))[0]
        del manifest["checkpoint"]["seen_segments"]
        s.write_bytes(L.manifest(attempt), json.dumps(manifest).encode())
    monkeypatch.delenv("DUE_FAULTS")
    clock.advance(120)
    calls: list[int] = []
    unit = run(root, dup_api(calls), clock, now=T0).units[0]
    assert unit.resumed and calls[0] == 2, calls
    assert unit.counts["deduped"] == 1  # record 11 from page 1 was remembered across the crash
    ids = sorted(r["id"] for r in rows(s))
    assert ids == [10, 11, 20, 30, 31, 99]


# ---------------------------------------------------------------- compact values, parquet row groups


def test_pack_unpack_round_trip_including_09_checkpoint_lists() -> None:
    from due.run.spill import pack, unpack

    assert pack("abc", None) == "abc" and unpack("abc") == ("abc", None)  # full refresh: prefix only
    assert unpack(pack("abc", "2026-11-28T00:00:00Z")) == ("abc", "2026-11-28T00:00:00Z")
    assert unpack(["abc", None]) == ("abc", None)  # what 0.9 wrote in seen.json


def test_project_parquet_row_group_setting_is_honoured(make_project: Any) -> None:
    pq = pytest.importorskip("pyarrow.parquet")
    body = "request: { path: /x }\nprimary_key: id\ndestination: { format: parquet }"
    # 256MB = the reference budget (2,000-row conversion batches); 4KB groups: one batch per row group
    extra = "engine: { memory: 256MB, parquet_row_group_bytes: 4KB }\n"
    root = make_project(project_yaml(extra=extra), {"demo.yaml": source(body)})
    api = lambda r: httpx.Response(200, json=[{"id": i, "pad": "x" * 50} for i in range(5000)])  # noqa: E731
    unit = run(root, api, FakeClock(), now=T0).units[0]
    assert unit.status == "committed", unit.error
    s = store_of(root)
    (part,) = [f for f in s.list_files(f"{L.base}/data") if f.endswith(".parquet")]
    meta = pq.ParquetFile(s.root / part).metadata  # type: ignore[attr-defined]
    assert meta.num_rows == 5000 and meta.num_row_groups == 3  # 2000-row batches (convert_batch_rows)
