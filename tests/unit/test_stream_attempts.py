"""`retry.stream_attempts` (HLD §6, retry layer 3): a unit that fails transiently is tried again."""

from __future__ import annotations

from typing import Any

import httpx

from due.http import FakeClock
from tests.unit.test_m4 import T0, L, project_yaml, readable, rows, run, store_of

RETRY = "retry: {{ max_attempts: 2, backoff: {{ initial: 1s, max: 4s, multiplier: 2, jitter: none }}, stream_attempts: {n} }}"


def project(make_project: Any, attempts: int, body: str) -> Any:
    lines = "".join(f"    {line}\n" for line in body.strip().splitlines())
    src = (
        "spec_version: 1\nsource:\n  name: demo\n  base_url: https://api.test\n"
        f"  {RETRY.format(n=attempts)}\nstreams:\n  items:\n{lines}"
    )
    return make_project(project_yaml(), {"demo.yaml": src})


PAGED = ("request: { path: /x }\nprimary_key: id\npaginate: { type: page_number, size: 2 }\n"
         "destination: { part_max_records: 2, compression: none }")  # fmt: skip


def flaky(calls: list[int], *, fail_page: int, failures: int, status: int = 503) -> Any:
    """Pages of 2 records, 3 full pages then a short one; `fail_page` answers `status` `failures` times."""
    left = {"n": failures}

    def h(r: httpx.Request) -> httpx.Response:
        page = int(r.url.params.get("page", 1))
        calls.append(page)
        if page == fail_page and left["n"] > 0:
            left["n"] -= 1
            return httpx.Response(status, json={"error": "busy"})
        data = [{"id": page * 10 + i} for i in range(2)] if page <= 3 else [{"id": 99}]
        return httpx.Response(200, json=data)

    return h


def test_a_transient_failure_is_tried_again_from_the_last_checkpoint(make_project: Any) -> None:
    root = project(make_project, 2, PAGED)
    clock, calls = FakeClock(), []
    result = run(root, flaky(calls, fail_page=3, failures=2), clock, now=T0)  # 2 = every request retry
    unit = result.units[0]
    assert unit.status == "committed" and unit.attempts == 2 and unit.resumed
    assert calls == [1, 2, 3, 3, 3, 4]  # pages 1-2 were checkpointed: not fetched again
    assert 4.0 in clock.slept  # waited the backoff maximum before the second attempt
    assert any("attempt 1 of 2 failed" in w and "from its last checkpoint" in w for w in result.warnings)
    s = store_of(root)
    ids = sorted(r["id"] for r in rows(s))
    assert ids == [10, 11, 20, 21, 30, 31, 99]  # every record exactly once
    assert s.list_dir(f"{L.meta}/staging") == []


def test_one_attempt_means_no_stream_retry(make_project: Any) -> None:
    root = project(make_project, 1, PAGED)
    result = run(root, flaky([], fail_page=3, failures=2), FakeClock(), now=T0)
    unit = result.units[0]
    assert unit.status == "failed" and unit.attempts == 1 and "gave up after 2 attempt" in (unit.error or "")
    assert not result.warnings
    assert readable(store_of(root)) == []  # nothing readable; the checkpointed attempt waits for G6


def test_attempts_are_capped(make_project: Any) -> None:
    root = project(make_project, 3, PAGED)
    calls: list[int] = []
    result = run(root, flaky(calls, fail_page=2, failures=99), FakeClock(), now=T0)
    unit = result.units[0]
    assert unit.status == "failed" and unit.attempts == 3
    assert calls.count(2) == 6  # 3 stream attempts x 2 request attempts, then it gives up
    assert sum("failed (" in w for w in result.warnings) == 2


def test_client_errors_are_not_tried_again(make_project: Any) -> None:
    root = project(make_project, 3, PAGED)
    calls: list[int] = []
    result = run(root, flaky(calls, fail_page=2, failures=99, status=404), FakeClock(), now=T0)
    unit = result.units[0]
    assert unit.status == "failed" and unit.attempts == 1 and calls == [1, 2]  # a 404 won't fix itself


def test_a_stream_without_checkpoints_starts_fresh_and_leaves_no_debris(make_project: Any) -> None:
    root = project(make_project, 2, "request: { path: /x }\nprimary_key: id")
    left = {"n": 2}

    def h(r: httpx.Request) -> httpx.Response:
        if left["n"]:
            left["n"] -= 1
            return httpx.Response(502)
        return httpx.Response(200, json=[{"id": 1}, {"id": 2}])

    result = run(root, h, FakeClock(), now=T0)
    unit = result.units[0]
    assert unit.status == "committed" and unit.attempts == 2 and not unit.resumed
    assert not any("checkpoint" in w for w in result.warnings)
    s = store_of(root)
    assert sorted(r["id"] for r in rows(s)) == [1, 2] and s.list_dir(f"{L.meta}/staging") == []
