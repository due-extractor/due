"""End-to-end tier (plan §7): the real `due` executable driving whole workflows against a local HTTP API.

`due init` → `validate` → `run` → lake → `query`, then a second run after the API data changes
(`diff`, `runs`, `report`), and a failed run fixed with `due retry`. Each command runs as a subprocess,
the same way a user or a scheduler runs it. The API is `tests/e2e/fakeapi.py` on 127.0.0.1.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from due.errors import ExitCode
from tests.e2e.fakeapi import FakeApi, customer

pytestmark = pytest.mark.e2e


def _executable() -> str | None:
    """The `due` script installed beside this interpreter (works without an activated venv), else PATH."""
    scripts = Path(sys.executable).parent
    for name in ("due.exe", "due"):
        if (scripts / name).is_file():
            return str(scripts / name)
    return shutil.which("due")


DUE = _executable()
ENV = {**os.environ, "PYTHONIOENCODING": "utf-8", "NO_COLOR": "1", "COLUMNS": "200"}


def due(*args: str | Path, ok: bool = True) -> subprocess.CompletedProcess[str]:
    assert DUE, "the `due` executable was not found (install the project: uv sync)"
    result = subprocess.run(
        [DUE, *map(str, args)], capture_output=True, text=True, encoding="utf-8", env=ENV, check=False
    )
    if ok:
        assert result.returncode == ExitCode.OK, f"due {args}\n{result.stdout}\n{result.stderr}"
    return result


def query(project: Path, sql: str) -> list[dict[str, Any]]:
    out = due("query", sql, "-C", project, "--format", "json").stdout
    return [json.loads(line) for line in out.splitlines() if line.strip()]  # one JSON object per row


def run_id(result: subprocess.CompletedProcess[str]) -> str:
    first = result.stdout.splitlines()[0]  # `due run` starts with "run <id>"
    assert first.startswith("run "), result.stdout
    return first.split()[1]


def new_project(tmp_path: Path, api: FakeApi) -> Path:
    project = tmp_path / "shop"
    due("init", project)
    drafted = due("init", project, "--from-url", f"{api.url}/customers?page=1", "--name", "shop")
    assert "paginate next_url" in drafted.stdout and "key id" in drafted.stdout
    due("validate", project)
    return project


def test_init_run_change_run_diff_query(tmp_path: Path) -> None:
    with FakeApi(25) as api:
        project = new_project(tmp_path, api)
        api.requests.clear()  # `due init` probed the URL once

        first = due("run", "-C", project)
        assert "committed" in first.stdout
        assert len(api.requests) == 3  # 25 rows, 10 per page, followed the `next` links to the end
        assert query(project, "SELECT count(*) AS n FROM shop__customers__latest") == [{"n": 25}]
        (row,) = query(project, "SELECT * FROM shop__customers__latest WHERE id = 1")
        assert row["updated_at"] == "2026-01-01 00:00:00+00:00"  # TIMESTAMPTZ via pytz, shown in UTC
        emails = query(project, "SELECT DISTINCT email FROM shop__customers")
        assert emails and not any("@" in str(r["email"]) for r in emails)  # PII detector hashed them

        api.rows[4] = customer(5, updated="2026-02-01T00:00:00Z") | {"name": "Renamed"}
        api.rows.pop()  # customer 25 is deleted at the source
        api.rows.append(customer(26))
        second = due("run", "-C", project)

        latest = query(project, "SELECT id, name FROM shop__customers__latest ORDER BY id")
        assert [r["id"] for r in latest] == [*range(1, 25), 26]
        assert latest[4]["name"] == "Renamed"

        older, newer = run_id(first), run_id(second)
        diff = json.loads(due("diff", older, newer, "-C", project, "--json").stdout)
        assert (diff["added"], diff["removed"], diff["changed"]) == (["26"], ["25"], ["5"]), diff
        assert diff["unchanged"] == 23

        listing = due("runs", "-C", project).stdout
        assert older in listing and newer in listing
        report = due("report", newer, "-C", project).stdout
        assert newer in report
        assert (project / "lake" / "_due" / "runs" / f"{newer}.html").exists()


def test_failed_run_is_fixed_by_retry(tmp_path: Path) -> None:
    with FakeApi(25) as api:
        project = new_project(tmp_path, api)
        good = api.url
        api.url = f"{good}/broken"  # page 2's `next` link now points at a 404
        failed = due("run", "-C", project, ok=False)
        assert failed.returncode == ExitCode.FAILED, failed.stdout + failed.stderr

        api.url = good
        retried = due("retry", run_id(failed), "-C", project)
        assert "committed" in retried.stdout
        assert query(project, "SELECT count(*) AS n FROM shop__customers__latest") == [{"n": 25}]
