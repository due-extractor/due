"""M9 stage 3 (ADR-012 §3): streams and partitions run in parallel inside one `due run`, admitted by
memory, CPU and run.max_concurrency, with history deciding what is safe."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest

from due.http import FakeClock
from due.lake.layout import StreamLayout
from due.resources import resolve
from due.run.admission import Admission, Expected, expected
from due.run.runner import FaultInjected, RunResult, run_project
from due.spec import models as m
from due.spec.loader import load_project
from tests.unit.test_m4 import T0, project_yaml, store_of

MIB = 1024 * 1024


def src(name: str, streams: dict[str, str]) -> str:
    body = "".join(
        f"  {s}:\n" + "".join(f"    {line}\n" for line in spec.strip().splitlines())
        for s, spec in streams.items()
    )
    return f"spec_version: 1\nsource: {{ name: {name}, base_url: https://{name}.test }}\nstreams:\n{body}"


PAGED = "request: { path: /x }\nprimary_key: id\npaginate: { type: page_number, size: 2 }"


class SlowApi:
    """Async API: every request takes `delay` seconds of real time; tracks how many are in flight."""

    def __init__(self, delay: float = 0.15, pages: int = 3) -> None:
        self.delay, self.pages = delay, pages
        self.in_flight = 0
        self.most = 0
        self.log: list[str] = []

    async def __call__(self, r: httpx.Request) -> httpx.Response:
        self.in_flight += 1
        self.most = max(self.most, self.in_flight)
        self.log.append(f"{r.url.host}{r.url.path}?{r.url.query.decode()}")
        try:
            await asyncio.sleep(self.delay)
            page = int(r.url.params.get("page", "1"))
            if r.url.path.startswith("/item/"):
                return httpx.Response(200, json={"id": int(r.url.path.rsplit("/", 1)[1])})
            rows = [{"id": page * 10 + i, "t": "2026-11-28T01:00:00Z"} for i in range(2)]
            return httpx.Response(200, json=rows if page <= self.pages else [])
        finally:
            self.in_flight -= 1


def run(root: Path, api: Any, clock: FakeClock | None = None) -> RunResult:
    project = load_project(root, env={})
    transport = httpx.MockTransport(api)
    return asyncio.run(run_project(project, env={}, transport=transport, clock=clock or FakeClock(), now=T0))


def three_sources(make_project: Any, extra: str = "") -> Path:
    return make_project(
        project_yaml(extra=extra),
        {f"{n}.yaml": src(n, {"items": PAGED}) for n in ("alpha", "beta", "gamma")},
    )


# ---------------------------------------------------------------- the scheduler, end to end


def test_streams_overlap_and_history_unlocks_more_parallelism(make_project: Any) -> None:
    root = three_sources(make_project)
    first_api = SlowApi()
    first = run(root, first_api)
    assert all(u.status == "committed" for u in first.units), [u.error for u in first.units]
    # no history: each table is assumed to keep half a core busy -> two at a time, never three
    assert first_api.most == 2
    assert {u.cost.get("parallel") for u in first.units} >= {2}
    # recorded history shows these tables wait on the API (little CPU) -> all three together now
    second_api = SlowApi()
    run(root, second_api)
    assert second_api.most == 3


def test_max_concurrency_one_is_sequential(make_project: Any) -> None:
    root = three_sources(
        make_project, "run: { max_concurrency: 1, lock: { mode: wait, ttl: 1m, wait_timeout: 0s } }\n"
    )
    root.joinpath("due_project.yaml").write_text(
        root.joinpath("due_project.yaml")
        .read_text()
        .replace("run: { lock: { mode: wait, ttl: 1m, wait_timeout: 0s } }\n", "")
    )
    api = SlowApi()
    result = run(root, api)
    assert all(u.status == "committed" for u in result.units)
    assert api.most == 1 and all(u.cost.get("parallel") == 1 for u in result.units)


def test_results_come_back_in_plan_order(make_project: Any) -> None:
    root = three_sources(make_project)
    result = run(root, SlowApi())
    assert [u.source for u in result.units] == ["alpha", "beta", "gamma"]


def test_each_unit_counts_only_its_own_requests(make_project: Any) -> None:
    root = three_sources(make_project)
    api = SlowApi(pages=2)
    result = run(root, api)
    for unit in result.units:
        mine = [x for x in api.log if x.startswith(f"{unit.source}.test")]
        assert unit.cost["requests"] == len(mine) == 3, (unit.source, unit.cost)


def test_child_waits_for_its_parent(make_project: Any) -> None:
    streams = {
        "ids": "request: { path: /ids }\nprimary_key: id\npaginate: { type: page_number, size: 2 }",
        "items": 'request: { path: "/item/{{ parent.id }}" }\nrecords: "$"\nprimary_key: id\n'
        "parent: { stream: ids, key: id, max_concurrency: 4, mode: separate }",
    }
    root = make_project(
        project_yaml(), {"family.yaml": src("family", streams), "other.yaml": src("other", {"x": PAGED})}
    )
    api = SlowApi(pages=1)
    result = run(root, api)
    assert all(u.status == "committed" for u in result.units), [u.error for u in result.units]
    family = [x for x in api.log if x.startswith("family.test")]
    last_parent = max(i for i, x in enumerate(family) if "/ids" in x)
    first_child = min(i for i, x in enumerate(family) if "/item/" in x)
    assert last_parent < first_child  # the child read the parent's committed records


def test_partitions_run_in_parallel(make_project: Any) -> None:
    matrix = PAGED + '\nmatrix: { region: [eu, us, ap] }\nrequest: { path: "/{{ partition.region }}" }'
    matrix = matrix.replace("request: { path: /x }\n", "")
    root = make_project(project_yaml(), {"geo.yaml": src("geo", {"sales": matrix})})
    run(root, SlowApi())  # first run records history (I/O-bound)
    api = SlowApi()
    result = run(root, api)
    assert len(result.units) == 3 and all(u.status == "committed" for u in result.units)
    assert api.most == 3  # one stream, three partitions at once


def test_a_crash_in_one_stream_releases_every_lock(
    make_project: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = three_sources(make_project)
    monkeypatch.setenv("DUE_TESTING", "1")
    monkeypatch.setenv("DUE_FAULTS", "after_pointer")
    with pytest.raises(FaultInjected):
        run(root, SlowApi())
    s = store_of(root)
    for name in ("alpha", "beta", "gamma"):
        assert not s.exists(StreamLayout(name, "items").lock), name  # nobody waits for a stale lock
    monkeypatch.delenv("DUE_FAULTS")
    again = run(root, SlowApi())
    assert all(u.status == "committed" for u in again.units)


# ---------------------------------------------------------------- the admission policy


def admission(used_mb: float | None, *, max_concurrency: int = 8, base_mb: int = 60) -> Admission:
    budget = resolve(m.Engine(memory="256MB", keyindex_max_rows=1))
    return Admission(budget, max_concurrency, lambda: (None if used_mb is None else int(used_mb * MIB), None),
                     base_bytes=base_mb * MIB, max_cpu=1.0)  # fmt: skip


def job(mem_mb: int, cpu: float) -> Expected:
    return Expected(mem_mb * MIB, cpu, True)


def test_admission_reasons() -> None:
    a = admission(80)
    assert a.why_not(job(500, 1.0), []) is None  # nothing running: always start
    assert a.why_not(job(20, 0.1), [job(20, 0.1)]) is None
    assert "max_concurrency" in (admission(80, max_concurrency=1).why_not(job(1, 0.1), [job(1, 0.1)]) or "")
    assert "pressure" in (admission(230).why_not(job(1, 0.1), [job(1, 0.1)]) or "")  # 230 MB >= 85% of 256
    assert "memory" in (a.why_not(job(120, 0.1), [job(60, 0.1)]) or "")  # 60 base + 60 + 120 > 217
    assert "CPU" in (a.why_not(job(10, 0.6), [job(10, 0.5)]) or "")
    assert a.why_not(job(10, 0.5), [job(10, 0.5)]) is None  # exactly one core: allowed
    assert admission(None).why_not(job(10, 0.2), [job(10, 0.2)]) is None  # no memory figures (macOS)


def test_expected_cost_from_history() -> None:
    fresh = expected([{}], base_bytes=60 * MIB)
    assert not fresh.known and fresh.memory_bytes == 64 * MIB and fresh.cpu == 0.5
    states = [{"history": [{"cost": {"peak_mb": 160, "cpu_s": 9, "wall_s": 10}},
                           {"cost": {"peak_mb": 120, "cpu_s": 1, "wall_s": 10}}]}]  # fmt: skip
    known = expected(states, base_bytes=60 * MIB)
    assert known.known and known.memory_bytes == 100 * MIB and known.cpu == pytest.approx(0.9)  # worst run
    io_bound = expected([{"history": [{"cost": {"peak_mb": 61, "cpu_s": 0.01, "wall_s": 10}}]}], 60 * MIB)
    assert io_bound.memory_bytes == 8 * MIB and io_bound.cpu == 0.05  # floors


def test_cpu_is_split_fairly_between_overlapping_units() -> None:
    from due.run.cost import SharedCpu

    now = [0.0]
    share = SharedCpu(lambda: now[0])
    share.join("a")  # a alone for 2 s
    now[0] = 2.0
    share.join("b")  # a and b together for 2 s (1 s each)
    now[0] = 4.0
    assert share.leave("a") == (3.0, 2)
    now[0] = 5.0  # b alone for 1 s
    assert share.leave("b") == (2.0, 2)  # 3 + 2 = the 5 s the process spent
    assert share.active() == 0


def test_first_run_parquet_estimate_includes_its_row_groups() -> None:
    plain = expected([{}], base_bytes=60 * MIB)
    parquet = expected([{}], base_bytes=60 * MIB, row_group_bytes=16 * MIB)
    assert parquet.memory_bytes == plain.memory_bytes + 4 * 16 * MIB  # 64 + 64 MB at the 256MB budget
    assert not parquet.known
    with_history = expected(
        [{"history": [{"cost": {"peak_mb": 150, "cpu_s": 1, "wall_s": 2}}]}],
        60 * MIB,
        row_group_bytes=16 * MIB,
    )
    assert with_history.memory_bytes == 90 * MIB  # measured history wins over any estimate


def test_short_runs_do_not_inflate_the_cpu_estimate() -> None:
    """A 0.08 s run measured 0.07 CPU s (interpreter start-up): that is not 88% of a core."""
    tiny = expected([{"history": [{"cost": {"peak_mb": 90, "cpu_s": 0.07, "wall_s": 0.08}}]}], 60 * MIB)
    assert tiny.known and tiny.cpu == 0.05  # short runs count as light
    mixed = expected(
        [
            {
                "history": [
                    {"cost": {"peak_mb": 90, "cpu_s": 0.07, "wall_s": 0.08}},
                    {"cost": {"peak_mb": 90, "cpu_s": 6.0, "wall_s": 20.0}},
                ]
            }
        ],
        60 * MIB,
    )
    assert mixed.cpu == pytest.approx(0.3)  # only the run long enough to judge counts
