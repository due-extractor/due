"""M9 stage 5 (ADR-012 §5): slots per table for orchestrators, and the per-table Airflow DAG."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from due.devx import slots
from due.devx.airflow import dag_file
from due.devx.slots import Capacity, parse_capacity, plan_json, table_needs
from due.errors import ConfigError
from due.spec.loader import load_project
from tests.unit.test_m4 import project_yaml

MIB = 1024 * 1024
GIB = 1024 * MIB


def project(make_project: Any) -> Path:
    stream = "request: { path: /x }\nprimary_key: id"
    child = 'request: { path: "/i/{{ parent.id }}" }\nprimary_key: id\nparent: { stream: ids, key: id }'
    body = "spec_version: 1\nsource: { name: shop, base_url: https://shop.test }\nstreams:\n" + "".join(
        f"  {name}:\n" + "".join(f"    {line}\n" for line in spec.splitlines())
        for name, spec in {
            "ids": stream,
            "items": child,
            "big": stream + "\ndestination: { format: parquet }",
        }.items()
    )
    return make_project(project_yaml(), {"shop.yaml": body})


def history(peak_mb: float, cpu_s: float, wall_s: float) -> list[dict[str, Any]]:
    return [
        {
            "history": [
                {"window": "w", "fetched": 1, "cost": {"peak_mb": peak_mb, "cpu_s": cpu_s, "wall_s": wall_s}}
            ]
        }
    ]


def test_slots_follow_measured_memory_or_cpu_whichever_binds(
    make_project: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    loaded = load_project(project(make_project), env={})
    measured = {
        "shop.ids": history(80, 1, 10),  # light: 80 MB, 0.1 core
        "shop.items": history(400, 9, 10),  # heavy CPU: 0.9 core
        "shop.big": history(1500, 1, 10),  # heavy memory
    }
    monkeypatch.setattr(slots, "stream_states", lambda p, s, n: measured[f"{s}.{n}"])
    machine = Capacity(4 * GIB, 2.0, "given")
    needs = {n.table: n for n in table_needs(loaded, machine)}
    assert needs["shop.ids"].slots == 5  # max(80x1.25 / 4096, 0.1 / 2) = 5%
    assert needs["shop.items"].slots == 45  # CPU binds: 0.9 / 2 cores = 45%
    assert needs["shop.big"].slots == 46  # memory binds: 1500 x 1.25 / 4096 = 45.8%
    assert needs["shop.items"].after == ("shop.ids",) and needs["shop.ids"].basis == "measured"


def test_never_run_tables_get_the_conservative_estimate(make_project: Any) -> None:
    loaded = load_project(project(make_project), env={})
    plan = plan_json(loaded, Capacity(4 * GIB, 2.0, "given"))
    by = {t["table"]: t for t in plan["tables"]}
    assert all(t["basis"] == "first-run estimate" for t in plan["tables"])
    assert by["shop.big"]["memory_mb"] > by["shop.ids"]["memory_mb"]  # Parquet buffers row groups too
    assert by["shop.ids"]["slots"] == 25  # 0.5 core of 2
    assert by["shop.ids"]["budget_mb"] == 1024  # 25 of 100 slots of 4 GB: DUE's budget matches the slots
    assert plan["pool_slots"] == 100 and plan["capacity"]["memory_mb"] == 4096


def test_capacity_parsing() -> None:
    given = parse_capacity("memory=8GB,cpus=4")
    assert (given.memory_bytes, given.cores, given.source) == (8 * GIB, 4.0, "given")
    auto = parse_capacity("auto")
    assert auto.memory_bytes >= 128 * MIB and auto.cores >= 1
    partial = parse_capacity("cpus=3")
    assert partial.cores == 3.0 and partial.source == "given + detected"
    with pytest.raises(ConfigError, match="capacity"):
        parse_capacity("ram=lots")


def test_plan_json_cli(make_project: Any, tmp_path: Path) -> None:
    from due.cli.main import app

    root = project(make_project)
    out = tmp_path / "slots.json"
    result = CliRunner().invoke(
        app, ["plan", "-C", str(root), "--json", "--capacity", "memory=2GB,cpus=1", "-o", str(out)]
    )
    assert result.exit_code == 0, result.stdout
    doc = json.loads(out.read_text())
    assert [t["table"] for t in doc["tables"]] == ["shop.ids", "shop.items", "shop.big"]
    assert doc["capacity"] == {"memory_mb": 2048, "cores": 1.0, "source": "given"}


# ---------------------------------------------------------------- the generated DAG, executed


class FakeTask:
    def __init__(self, **kw: Any) -> None:
        self.kw, self.downstream = kw, []
        FakeDag.current.tasks.append(self)

    def __rshift__(self, other: Any) -> Any:
        self.downstream.append(other)
        return other

    def __rrshift__(self, others: list[FakeTask]) -> FakeTask:
        for task in others:
            task.downstream.append(self)
        return self


class FakeDag:
    current: FakeDag

    def __init__(self, **kw: Any) -> None:
        self.kw, self.tasks = kw, []

    def __enter__(self) -> FakeDag:
        FakeDag.current = self
        return self

    def __exit__(self, *exc: object) -> None:
        pass


def load_dag(path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeDag:
    bash = types.ModuleType("airflow.providers.standard.operators.bash")
    bash.BashOperator = FakeTask  # type: ignore[attr-defined]
    sdk = types.ModuleType("airflow.sdk")
    sdk.DAG = FakeDag  # type: ignore[attr-defined]
    for name, module in {"airflow.providers.standard.operators.bash": bash, "airflow.sdk": sdk}.items():
        monkeypatch.setitem(sys.modules, name, module)
    source = path.read_text(encoding="utf-8")
    exec(compile(source, str(path), "exec"), {"__file__": str(path), "__name__": "dag"})
    return FakeDag.current


def test_airflow_dag_has_one_sized_task_per_table(
    make_project: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loaded = load_project(project(make_project), env={})
    name, text = dag_file(
        loaded, selection=None, expr="0 5 * * *", profile="prod", capacity=Capacity(4 * GIB, 2.0, "given"),
        capacity_arg="auto", project_path="/srv/due/shop", due="/opt/due/venv/bin/due", slug="shop",
    )  # fmt: skip
    assert name == "dags/due_shop.py"
    path = tmp_path / "due_shop.py"
    path.write_text(text, encoding="utf-8")
    dag = load_dag(path, monkeypatch)
    assert (
        dag.kw["dag_id"] == "due_shop"
        and dag.kw["schedule"] == "0 5 * * *"
        and dag.kw["max_active_runs"] == 1
    )
    tasks = {t.kw["task_id"]: t for t in dag.tasks}
    assert set(tasks) == {"shop__ids", "shop__items", "shop__big", "refresh_slots"}
    ids = tasks["shop__ids"].kw
    assert ids["bash_command"] == "/opt/due/venv/bin/due run shop.ids --project /srv/due/shop --profile prod"
    assert ids["pool"] == "due_shop" and ids["pool_slots"] == 25 and ids["append_env"]
    assert ids["env"] == {"DUE__ENGINE__MEMORY": "1024MB"}  # the memory its 25 slots stand for
    assert tasks["shop__items"] in tasks["shop__ids"].downstream  # child after parent
    assert all(tasks["refresh_slots"] in t.downstream for k, t in tasks.items() if k != "refresh_slots")
    refresh = tasks["refresh_slots"].kw
    assert "plan --json --capacity auto --project /srv/due/shop --profile prod -o" in refresh["bash_command"]
    assert refresh["bash_command"].endswith("due_shop.slots.json") and refresh["trigger_rule"] == "all_done"

    # after a run, the refresh task wrote new measurements: the next parse uses them
    refreshed = json.loads(text.split("EXPORTED = json.loads(")[1].split(")  # the slots")[0].strip("'\""))
    refreshed["tables"][0].update(slots=60, budget_mb=2457)
    (tmp_path / "due_shop.slots.json").write_text(json.dumps(refreshed), encoding="utf-8")
    again = {t.kw["task_id"]: t for t in load_dag(path, monkeypatch).tasks}
    assert (
        again["shop__ids"].kw["pool_slots"] == 60
        and again["shop__ids"].kw["env"]["DUE__ENGINE__MEMORY"] == "2457MB"
    )
