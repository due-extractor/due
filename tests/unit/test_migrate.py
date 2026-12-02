"""`due migrate` (NFR8): spec files are upgraded one version at a time, keeping comments."""

from __future__ import annotations

from collections.abc import MutableMapping
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from due.cli.main import app
from due.spec import migrate as mig
from tests.unit.test_m4 import project_yaml, source


def make(make_project: Any) -> Path:
    root: Path = make_project(project_yaml(), {"demo.yaml": source("request: { path: /x }\nprimary_key: id")})
    return root


def invoke(*args: str) -> Any:
    return CliRunner().invoke(app, ["migrate", *args])


def test_v1_files_are_current(make_project: Any) -> None:
    root = make(make_project)
    result = invoke("-C", str(root))
    assert result.exit_code == 0, result.stdout
    assert "all 2 file(s) are at spec_version 1" in result.stdout
    assert invoke("-C", str(root), "--check").exit_code == 0


def test_a_file_for_a_newer_due_or_without_a_version_is_reported(make_project: Any) -> None:
    root = make(make_project)
    src = root / "sources" / "demo.yaml"
    src.write_text(
        src.read_text(encoding="utf-8").replace("spec_version: 1", "spec_version: 7"), encoding="utf-8"
    )
    result = invoke("-C", str(root))
    assert result.exit_code == 2 and "written for a newer DUE (spec_version 7" in result.stdout
    src.write_text(src.read_text(encoding="utf-8").replace("spec_version: 7\n", ""), encoding="utf-8")
    assert "no spec_version" in invoke("-C", str(root)).stdout


def test_an_older_file_is_upgraded_step_by_step_keeping_comments(
    make_project: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pretend spec v2 that renamed `primary_key` to `key`: the mechanism a real v2 would use."""

    def rename(doc: MutableMapping[str, Any], kind: str) -> list[str]:
        if kind != "source":
            return []
        for stream in doc.get("streams", {}).values():
            if "primary_key" in stream:
                stream["key"] = stream.pop("primary_key")
        return ["streams.*.primary_key -> key"]

    monkeypatch.setattr(mig, "CURRENT", 2)
    monkeypatch.setattr(mig, "MIGRATIONS", {1: rename})
    root = make(make_project)
    src = root / "sources" / "demo.yaml"
    src.write_text("# my API\n" + src.read_text(encoding="utf-8"), encoding="utf-8")
    before = src.read_text(encoding="utf-8")

    check = invoke("-C", str(root), "--check")
    assert check.exit_code == 1 and "2 file(s) need `due migrate`" in check.stdout
    assert src.read_text(encoding="utf-8") == before  # --check changes nothing

    result = invoke("-C", str(root))
    assert result.exit_code == 0 and "migrated 2 file(s) to spec_version 2" in result.stdout
    text = src.read_text(encoding="utf-8")
    assert text.startswith("# my API\n") and "spec_version: 2" in text
    assert "key: id" in text and "primary_key" not in text
    assert "streams.*.primary_key -> key" in result.stdout
    assert invoke("-C", str(root), "--check").exit_code == 0  # now current


def test_a_missing_step_is_an_error(make_project: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mig, "CURRENT", 2)
    root = make(make_project)
    result = invoke("-C", str(root))
    assert result.exit_code == 2 and "no migration from spec_version 1" in result.stdout
