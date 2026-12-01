"""M9 stage 1 (ADR-012 §1): every unit's cost — memory, CPU, time, requests, 429s — is measured and kept."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from due.cli.main import _duration_text, _peak_text
from due.http import FakeClock
from due.lake.layout import run_summary
from due.observe import lineage
from due.observe.report import render
from due.run.cost import MIB, CostMeter, memory
from due.run.runner import FaultInjected
from due.units import format_seconds
from tests.unit.test_m4 import PAGED, T0, L, project_yaml, run, source, store_of


def test_memory_is_reported_on_this_platform() -> None:
    current, peak = memory()
    assert peak is not None and peak > 0
    assert current is None or 0 < current <= peak * 2  # current may be missing (macOS); never absurd


def test_meter_catches_a_spike_even_after_it_is_freed() -> None:
    meter = CostMeter(0.01).start()
    block = bytearray(64 * MIB)
    for i in range(0, len(block), 4096):  # touch every page so it is really resident
        block[i] = 1
    del block
    cost = meter.stop()
    assert cost["peak_mb"] is not None and cost["peak_mb"] >= 60
    assert cost["wall_s"] >= 0 and cost["cpu_s"] >= 0


def test_unit_and_run_cost_land_in_summary_and_state_history(make_project: Any) -> None:
    root = make_project(project_yaml(), {"demo.yaml": source(PAGED)})
    calls: list[int] = []

    def api(r: httpx.Request) -> httpx.Response:
        page = int(r.url.params["page"])
        calls.append(page)
        if page == 2 and calls.count(2) == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})  # throttled once, then fine
        return httpx.Response(200, json=[{"id": page * 10 + i} for i in range(2)] if page <= 3 else [])

    result = run(root, api, FakeClock(), now=T0)
    unit = result.units[0]
    assert unit.status == "committed", unit.error
    assert {"peak_mb", "cpu_s", "wall_s", "requests", "throttled"} <= set(unit.cost)
    assert unit.cost["requests"] == len(calls) and unit.cost["throttled"] == 1
    s = store_of(root)
    summary = s.read_json(run_summary(result.run_id))[0]
    assert summary["units"][0]["cost"]["throttled"] == 1
    assert summary["cost"]["requests"] == len(calls) and summary["cost"]["peak_mb"] >= unit.cost["peak_mb"]
    history = s.read_json(L.state(None))[0]["history"]
    assert history[-1]["cost"]["requests"] == len(calls)  # the next run can read what this table needed


def test_failed_unit_keeps_its_cost(make_project: Any) -> None:
    root = make_project(project_yaml(), {"demo.yaml": source(PAGED)})
    unit = run(root, lambda r: httpx.Response(404, text="gone"), FakeClock(), now=T0).units[0]
    assert unit.status == "failed"
    assert unit.cost["requests"] == 1 and unit.cost["wall_s"] >= 0


def test_state_rolled_forward_after_a_crash_keeps_the_cost(
    make_project: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_project(project_yaml(), {"demo.yaml": source(PAGED)})
    api = lambda r: httpx.Response(200, json=[{"id": 1}] if r.url.params["page"] == "1" else [])  # noqa: E731
    clock = FakeClock()
    monkeypatch.setenv("DUE_TESTING", "1")
    monkeypatch.setenv("DUE_FAULTS", "after_manifest_committed")  # data committed, state not yet
    with pytest.raises(FaultInjected):
        run(root, api, clock, now=T0)
    monkeypatch.delenv("DUE_FAULTS")
    clock.advance(120)
    run(root, api, clock, now=T0)  # recovery rolls state forward from the committed manifest
    history = store_of(root).read_json(L.state(None))[0]["history"]
    assert history and "cost" in history[0] and history[0]["cost"]["requests"] >= 1


def test_report_runs_and_metrics_show_the_cost() -> None:
    summary = {
        "run_id": "R1", "profile": "dev", "exit_code": 0, "due_version": "x",
        "started_at": "2026-12-01T06:00:00+00:00", "finished_at": "2026-12-01T06:01:35+00:00",
        "cost": {"peak_mb": 181.4, "cpu_s": 12.5, "wall_s": 95.0, "requests": 40, "throttled": 3},
        "units": [{"source": "a", "stream": "b", "status": "committed", "window": "w",
                   "counts": {"written": 5, "fetched": 5},
                   "cost": {"peak_mb": 181.4, "cpu_s": 12.5, "wall_s": 95.0, "requests": 40, "throttled": 3}}],
    }  # fmt: skip
    html = render(summary, "proj")
    assert "181 MB" in html and "peak memory" in html and "40 (3)" in html and "1m 35s" in html
    assert _peak_text(summary) == "181" and _duration_text(summary) == "1m 35s"
    old = {k: v for k, v in summary.items() if k != "cost"} | {"units": [{"status": "committed"}]}
    assert _peak_text(old) == "-" and "-" in render(old, "proj")  # runs from before 1.0 still render

    seen: list[tuple[str, float]] = []

    def inst(name: str) -> SimpleNamespace:
        return SimpleNamespace(
            add=lambda v, a: seen.append((name, v)), record=lambda v, a: seen.append((name, v))
        )

    meter = SimpleNamespace(
        create_counter=lambda name, unit: inst(name), create_histogram=lambda name, unit: inst(name)
    )
    lineage.record_metrics(meter, summary)
    assert ("due.unit.peak_memory", 181.4) in seen and ("due.http.throttled", 3) in seen
    assert ("due.unit.cpu_time", 12.5) in seen and ("due.http.requests", 40) in seen


def test_format_seconds() -> None:
    assert [format_seconds(s) for s in (0.4, 4, 95.2, 3725)] == ["0s", "4s", "1m 35s", "1h 2m"]


def test_summary_json_is_plain_json(make_project: Any) -> None:
    root = make_project(project_yaml(), {"demo.yaml": source(PAGED)})
    result = run(root, lambda r: httpx.Response(200, json=[]), FakeClock(), now=T0)
    raw = store_of(root).read_bytes(run_summary(result.run_id))
    assert raw is not None and json.loads(raw)["cost"]["requests"] >= 1
