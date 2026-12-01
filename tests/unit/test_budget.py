"""M9 stage 2 (ADR-012 §2): one memory budget per process, limits derived from it, enforced while running."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from due import resources
from due.errors import ConfigError
from due.http import FakeClock
from due.resources import Budget, Guard, MemoryBudgetExceeded, container_limit, resolve
from due.spec import models as m
from tests.unit.test_m4 import PAGED, T0, L, project_yaml, rows, run, source, store_of

MIB = 1024 * 1024


def engine(**kw: Any) -> m.Engine:
    return m.Engine(**{"keyindex_max_rows": 20_000_000, **kw})


# ---------------------------------------------------------------- detection


def cgroup_tree(tmp_path: Path, proc: str, files: dict[str, str]) -> Path:
    (tmp_path / "proc/self").mkdir(parents=True)
    (tmp_path / "proc/self/cgroup").write_text(proc)
    for rel, value in files.items():
        path = tmp_path / "sys/fs/cgroup" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
    return tmp_path


def test_cgroup_v2_limit_is_found(tmp_path: Path) -> None:
    root = cgroup_tree(tmp_path, "0::/kubepods/pod1\n", {"kubepods/pod1/memory.max": str(512 * MIB)})
    assert container_limit(root) == (512 * MIB, "container limit (cgroup v2)")


def test_cgroup_v1_limit_is_found_with_combined_controllers(tmp_path: Path) -> None:
    proc = "12:cpu,cpuacct:/docker/abc\n7:memory:/docker/abc\n"
    root = cgroup_tree(tmp_path, proc, {"memory/docker/abc/memory.limit_in_bytes": str(1024 * MIB)})
    assert container_limit(root) == (1024 * MIB, "container limit (cgroup v1)")


@pytest.mark.parametrize("value", ["max", "9223372036854771712", "garbage", ""])
def test_unlimited_or_unreadable_limits_are_ignored(tmp_path: Path, value: str) -> None:
    root = cgroup_tree(tmp_path, "0::/\n", {"memory.max": value})
    assert container_limit(root) is None


# ---------------------------------------------------------------- the budget and its derived limits


def test_auto_uses_the_container_limit_else_the_default() -> None:
    in_pod = resolve(engine(), detect=lambda: (1024 * MIB, "container limit (cgroup v2)"))
    assert in_pod.bytes == 1024 * MIB and in_pod.source.startswith("container")
    bare = resolve(engine(), detect=lambda: None)
    assert bare.bytes == 512 * MIB and bare.source.startswith("default")
    assert "set engine.memory" in bare.describe() and "set engine.memory" not in in_pod.describe()


def test_limits_scale_from_the_measured_reference_within_bounds() -> None:
    ref = resolve(engine(memory="256MB"))  # the reference budget: the measured values exactly
    assert (ref.dedup_keys, ref.keyindex_rows, ref.row_group_bytes, ref.convert_batch_rows) == (
        200_000, 200_000, 16 * MIB, 2_000,
    )  # fmt: skip
    big = resolve(engine(memory="2GB"))
    assert big.dedup_keys == 1_600_000 and big.row_group_bytes == 128 * MIB  # x8, capped at 128MB
    assert big.convert_batch_rows == 16_000
    small = resolve(engine(memory="128MB"))
    assert (
        small.dedup_keys == 100_000 and small.row_group_bytes == 8 * MIB and small.convert_batch_rows == 1_000
    )
    assert small.soft_bytes == int(128 * MIB * 0.85) and small.hard_bytes == int(128 * MIB * 0.95)


def test_explicit_settings_win_over_the_budget() -> None:
    b = resolve(engine(memory="256MB", dedup_memory_records=1234, parquet_row_group_bytes="2MB"))
    assert b.dedup_keys == 1234 and b.row_group_bytes == 2 * MIB and b.keyindex_rows == 200_000


def test_budgets_below_the_minimum_and_bad_sizes_are_refused() -> None:
    with pytest.raises(ConfigError, match="below the minimum"):
        resolve(engine(memory="64MB"))
    with pytest.raises(ValueError):
        engine(memory="lots")


# ---------------------------------------------------------------- the guard


def guard_with(used_mb: float, budget_mb: int = 256) -> Guard:
    budget = resolve(engine(memory=f"{budget_mb}MB"))
    return Guard(budget, "demo.items", lambda: (int(used_mb * MIB), None))


def test_guard_adapts_at_the_soft_ratio_then_fails_at_the_hard_ratio() -> None:
    calls: list[str] = []
    g = guard_with(200)  # 78% of 256: fine
    g.on_pressure.append(lambda: calls.append("spill"))
    g.check()
    assert not g.pressure and calls == []
    g.memory = lambda: (int(225 * MIB), None)  # 88%: pressure, spill once
    g.check()
    g.check()
    assert g.pressure and calls == ["spill"]
    g.memory = lambda: (int(250 * MIB), None)  # 98%: stop cleanly
    with pytest.raises(MemoryBudgetExceeded, match=r"demo\.items: memory 250 MB reached the budget 256 MB"):
        g.check("on page 7")


def test_guard_is_quiet_where_the_os_reports_no_current_memory() -> None:
    g = Guard(resolve(engine(memory="256MB")), "x", lambda: (None, 999 * MIB))
    g.check()  # no figure, no decision


def test_large_json_body_is_refused_before_parsing() -> None:
    g = guard_with(80, budget_mb=256)
    g.check_parse(10 * MIB)  # 10 MB x 5 = 50 MB more: fits
    with pytest.raises(MemoryBudgetExceeded, match="needs about 200 MB to parse"):
        g.check_parse(40 * MIB)  # 40 MB x 5 = 200 MB more: would not fit


# ---------------------------------------------------------------- end to end through the runner


def test_run_reports_its_budget(make_project: Any) -> None:
    root = make_project(project_yaml(extra="engine: { memory: 300MB }\n"), {"demo.yaml": source(PAGED)})
    result = run(root, lambda r: httpx.Response(200, json=[]), FakeClock(), now=T0)
    assert result.budget["mb"] == 300 and result.budget["source"] == "engine.memory"
    from due.lake.layout import run_summary

    assert store_of(root).read_json(run_summary(result.run_id))[0]["budget"]["mb"] == 300


def test_unit_over_budget_fails_cleanly_and_the_next_run_resumes(
    make_project: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_project(project_yaml(extra="engine: { memory: 256MB }\n"), {"demo.yaml": source(PAGED)})
    calls: list[int] = []

    def api(r: httpx.Request) -> httpx.Response:
        page = int(r.url.params["page"])
        calls.append(page)
        return httpx.Response(200, json=[{"id": page * 10 + i} for i in range(2)] if page <= 3 else [])

    def fake_memory() -> tuple[int, None]:  # once page 3 is fetched: 250 MB, over the 95% hard limit
        return (250 * MIB if 3 in calls else 60 * MIB), None

    monkeypatch.setattr("due.run.runner.memory", fake_memory)
    clock = FakeClock()
    unit = run(root, api, clock, now=T0).units[0]
    assert unit.status == "failed" and "reached the budget 256 MB" in (unit.error or "")
    assert unit.cost["requests"] >= 3  # the failed unit keeps its cost
    s = store_of(root)
    assert s.list_dir(f"{L.meta}/staging")  # staged pages kept for resume (G6)
    monkeypatch.setattr("due.run.runner.memory", lambda: (60 * MIB, None))
    calls.clear()
    clock.advance(120)
    again = run(root, api, clock, now=T0).units[0]  # the lock was released, so this run can proceed
    assert again.status == "committed" and again.resumed and calls[0] > 1  # resumed, not from page 1
    assert sorted(r["id"] for r in rows(s)) == [10, 11, 20, 21, 30, 31]


def test_pressure_spills_the_dedup_map_early(make_project: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from due.run import spill

    root = make_project(project_yaml(extra="engine: { memory: 256MB }\n"), {"demo.yaml": source(PAGED)})
    spilled: list[str] = []
    real = spill.SpillMap.spill_now

    def watch(self: spill.SpillMap) -> None:
        spilled.append(self.name)
        real(self)

    monkeypatch.setattr(spill.SpillMap, "spill_now", watch)
    monkeypatch.setattr("due.run.runner.memory", lambda: (int(225 * MIB), None))  # 88%: pressure, not fatal
    api = lambda r: httpx.Response(200, json=[{"id": 1}] if r.url.params["page"] == "1" else [])  # noqa: E731
    unit = run(root, api, FakeClock(), now=T0).units[0]
    assert unit.status == "committed" and "seen" in spilled


def test_huge_single_json_response_is_refused_with_a_clear_message(
    make_project: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = "request: { path: /report }\nrecords: rows\nprimary_key: id"
    root = make_project(project_yaml(extra="engine: { memory: 128MB }\n"), {"demo.yaml": source(body)})
    big = json.dumps({"rows": [{"id": i, "pad": "x" * 200} for i in range(120_000)]})  # ~27 MB
    monkeypatch.setattr("due.run.runner.memory", lambda: (60 * MIB, None))
    monkeypatch.setattr(resources.Guard, "current", lambda self: 60 * MIB)
    unit = run(root, lambda r: httpx.Response(200, text=big), FakeClock(), now=T0).units[0]
    assert unit.status == "failed"
    assert "needs about" in (unit.error or "") and "use the API's paging" in (unit.error or "")


def test_budget_dataclass_round_trip() -> None:
    b = resolve(engine(memory="1GB"))
    assert isinstance(b, Budget) and b.as_dict()["mb"] == 1024 and b.as_dict()["row_group_mb"] == 64.0
    assert SimpleNamespace(**b.as_dict()).source == "engine.memory"
