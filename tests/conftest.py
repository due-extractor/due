from __future__ import annotations

import textwrap
from collections.abc import Callable
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CONNECTORS = REPO_ROOT / "connectors"

MakeProject = Callable[..., Path]


@pytest.fixture
def connectors_dir() -> Path:
    return CONNECTORS


@pytest.fixture
def make_project(tmp_path: Path) -> MakeProject:
    """Write a throwaway project: make_project(project_yaml, {"name.yaml": source_yaml}, hooks={...})."""

    def _make(
        project: str = "spec_version: 1\nname: t\n",
        sources: dict[str, str] | None = None,
        hooks: dict[str, str] | None = None,
    ) -> Path:
        (tmp_path / "due_project.yaml").write_text(textwrap.dedent(project), encoding="utf-8")
        src_dir = tmp_path / "sources"
        src_dir.mkdir(exist_ok=True)
        for name, text in (sources or {}).items():
            (src_dir / name).write_text(textwrap.dedent(text), encoding="utf-8")
        if hooks:
            hook_dir = tmp_path / "hooks"
            hook_dir.mkdir(exist_ok=True)
            for name, text in hooks.items():
                (hook_dir / name).write_text(text, encoding="utf-8")
        return tmp_path

    return _make


MINIMAL_SOURCE = """\
spec_version: 1
source:
  name: demo
  base_url: https://example.test
streams:
  items:
    request: { path: /items }
"""


@pytest.fixture(autouse=True)
def _isolated_state_dir(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    """Machine-local state (shared rate slots) per test, never the user's real ~/.cache/due."""
    monkeypatch.setenv("DUE_STATE_DIR", str(tmp_path_factory.mktemp("due-state")))
