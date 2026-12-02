"""Page retry and `retry.on_poison_page` (LLD §6): a page that keeps failing to decode."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from due.errors import ConfigError
from due.http import FakeClock
from due.spec.loader import load_project
from tests.unit.test_m4 import T0, L, project_yaml, read_records, rows, run, store_of

PAGED = ("request: { path: /x }\nprimary_key: id\npaginate: { type: page_number, size: 2 }\n"
         "destination: { part_max_records: 2, compression: none }")  # fmt: skip
BAD = b'{"broken": '


def project(make_project: Any, body: str = PAGED, poison: str = "fail") -> Any:
    lines = "".join(f"    {line}\n" for line in body.strip().splitlines())
    src = (
        "spec_version: 1\nsource:\n  name: demo\n  base_url: https://api.test\n"
        f"  retry: {{ on_poison_page: {poison}, backoff: {{ initial: 1s, max: 4s, multiplier: 2, jitter: none }} }}\n"
        f"streams:\n  items:\n{lines}"
    )
    return make_project(project_yaml(), {"demo.yaml": src})


def api(calls: list[int], *, bad_page: int, bad_times: int) -> Any:
    left = {"n": bad_times}

    def h(r: httpx.Request) -> httpx.Response:
        page = int(r.url.params.get("page", 1))
        calls.append(page)
        if page == bad_page and left["n"] > 0:
            left["n"] -= 1
            return httpx.Response(200, content=BAD, headers={"content-type": "application/json"})
        data = [{"id": page * 10 + i} for i in range(2)] if page <= 3 else [{"id": 99}]
        return httpx.Response(200, json=data)

    return h


def test_a_page_that_fails_to_decode_once_is_fetched_again(make_project: Any) -> None:
    root = project(make_project)
    clock, calls = FakeClock(), []
    result = run(root, api(calls, bad_page=2, bad_times=1), clock, now=T0)
    unit = result.units[0]
    assert unit.status == "committed" and calls == [1, 2, 2, 3, 4]
    assert clock.slept == [1.0]  # the backoff before the page's second fetch
    assert sorted(r["id"] for r in rows(store_of(root))) == [10, 11, 20, 21, 30, 31, 99]
    assert unit.counts["poisoned_pages"] == 0


def test_fail_stops_the_stream_after_the_page_attempts(make_project: Any) -> None:
    root = project(make_project)
    calls: list[int] = []
    result = run(root, api(calls, bad_page=2, bad_times=99), FakeClock(), now=T0)
    unit = result.units[0]
    assert unit.status == "failed" and "page 2 failed to decode 3 times" in (unit.error or "")
    assert calls.count(2) == 3 and unit.attempts == 1  # not transient: no whole-stream retry


def test_skip_keeps_the_raw_page_alerts_and_carries_on(make_project: Any) -> None:
    root = project(make_project, poison="skip")
    calls: list[int] = []
    result = run(root, api(calls, bad_page=2, bad_times=99), FakeClock(), now=T0)
    unit = result.units[0]
    assert unit.status == "committed" and calls == [1, 2, 2, 2, 3, 4]
    assert sorted(r["id"] for r in rows(store_of(root))) == [10, 11, 30, 31, 99]  # page 2 is missing
    assert unit.counts["poisoned_pages"] == 1
    assert [e["event"] for e in unit.events] == ["page.poisoned"]
    s = store_of(root)
    kept = read_records(s, [f for f in s.list_files(f"{L.base}/_rejected") if "/part-" in f])
    assert len(kept) == 1 and kept[0]["_due_raw"] == BAD.decode()
    assert kept[0]["_due_reject_reason"].startswith("poison page: page 2 failed to decode 3 times")
    assert kept[0]["_due_page_status"] == 200 and "page=2" in kept[0]["_due_page_url"]
    assert any(e["event"] == "page.poisoned" and e["source"] == "demo" for e in result.events)


def test_skip_with_offsets(make_project: Any) -> None:
    body = PAGED.replace("{ type: page_number, size: 2 }", "{ type: offset_limit, limit: 2 }")
    root = project(make_project, body, poison="skip")
    offsets: list[int] = []

    def h(r: httpx.Request) -> httpx.Response:
        offset = int(r.url.params["offset"])
        offsets.append(offset)
        if offset == 2:
            return httpx.Response(200, content=BAD, headers={"content-type": "application/json"})
        return httpx.Response(200, json=[{"id": offset + i} for i in range(2)] if offset < 6 else [])

    result = run(root, h, FakeClock(), now=T0)
    assert result.units[0].status == "committed" and offsets == [0, 2, 2, 2, 4, 6]
    assert sorted(r["id"] for r in rows(store_of(root))) == [0, 1, 4, 5]


def test_skip_needs_paging_that_can_step_over_a_page(make_project: Any) -> None:
    cursor = PAGED.replace("{ type: page_number, size: 2 }", "{ type: cursor, cursor_path: next, param: c }")
    root = project(make_project, cursor, poison="skip")
    with pytest.raises(ConfigError, match="can't step over a page with 'cursor' paging"):
        load_project(root, env={})
