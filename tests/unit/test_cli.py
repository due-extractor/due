from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from due import __version__
from due.cli.main import app, run
from tests.conftest import MINIMAL_SOURCE, REPO_ROOT, MakeProject

runner = CliRunner()


def test_version_shows_byline() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.stdout.strip() == f"DUE {__version__} · by Abhishek Manjunatha"


def test_help_has_byline() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0 and "by Abhishek Manjunatha" in result.stdout


def test_validate_samples_all_profiles(connectors_dir: Path) -> None:
    result = runner.invoke(app, ["validate", str(connectors_dir)])
    assert result.exit_code == 0, result.stdout
    assert "profile dev" in result.stdout and "profile cloud" in result.stdout
    assert "valid" in result.stdout


def test_validate_single_source(connectors_dir: Path) -> None:
    result = runner.invoke(app, ["validate", str(connectors_dir / "sources" / "ecb.yaml")])
    assert result.exit_code == 0, result.stdout


def test_validate_reports_errors_with_exit_2(make_project: MakeProject) -> None:
    root = make_project(sources={"demo.yaml": MINIMAL_SOURCE.replace("path: /items", "pth: /items")})
    result = runner.invoke(app, ["validate", "-C", str(root)])
    assert result.exit_code == 2
    assert "unknown key 'pth'; did you mean 'path'?" in result.stdout


def test_validate_explains_bad_names_and_keeps_brackets(make_project: MakeProject) -> None:
    """A profile named `azure-sas` was reported as "should match pattern '^{0,62}$'": Rich took the
    `[a-z]` parts of the pattern for markup. Issue text is printed literally now."""
    project = "spec_version: 1\nname: t\nprofiles:\n  azure-sas: {}\n"
    root = make_project(project, {"demo.yaml": MINIMAL_SOURCE.replace("name: demo", "name: Demo")})
    result = runner.invoke(app, ["validate", "-C", str(root)])
    assert result.exit_code == 2
    assert "'azure-sas' is not a valid name: use lowercase letters, digits and underscores" in result.stdout
    assert "'Demo' is not a valid name" in result.stdout
    # A message we don't reword keeps its brackets (the project-name pattern also allows '-').
    root = make_project("spec_version: 1\nname: T\n", {"demo.yaml": MINIMAL_SOURCE})
    result = runner.invoke(app, ["validate", "-C", str(root)])
    assert result.exit_code == 2 and "^[a-z][a-z0-9_-]{0,62}$" in result.stdout


def test_validate_check_secrets_and_strict(
    make_project: MakeProject, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DUE_TEST_UNSET_TOKEN", raising=False)
    src = MINIMAL_SOURCE.replace(
        "  base_url: https://example.test\n",
        "  base_url: https://example.test\n  auth: { type: bearer, token: '${DUE_TEST_UNSET_TOKEN}' }\n",
    )
    root = make_project(sources={"demo.yaml": src})
    soft = runner.invoke(app, ["validate", str(root), "--check-secrets"])
    assert soft.exit_code == 0 and "DUE_TEST_UNSET_TOKEN" in soft.stdout
    strict = runner.invoke(app, ["validate", str(root), "--check-secrets", "--strict"])
    assert strict.exit_code == 2


def test_validate_specific_profile_and_broken_yaml(make_project: MakeProject) -> None:
    root = make_project(
        "spec_version: 1\nname: t\nprofiles: { dev: {}, prod: {} }\n", {"demo.yaml": MINIMAL_SOURCE}
    )
    result = runner.invoke(app, ["validate", str(root), "-p", "prod"])
    assert result.exit_code == 0 and "profile prod" in result.stdout and "profile dev" not in result.stdout
    (root / "due_project.yaml").write_text("name: [\n", encoding="utf-8")
    assert runner.invoke(app, ["validate", str(root)]).exit_code == 2


def test_config_show_levels(connectors_dir: Path) -> None:
    project = runner.invoke(app, ["config", "show", "-C", str(connectors_dir)], env={"COLUMNS": "200"})
    assert project.exit_code == 0 and "run.max_concurrency" in project.stdout
    source = runner.invoke(
        app, ["config", "show", "github", "-C", str(connectors_dir)], env={"COLUMNS": "200"}
    )
    assert "retry.max_attempts" in source.stdout and "${GITHUB_TOKEN:-}" in source.stdout
    stream = runner.invoke(
        app,
        ["config", "show", "usgs.earthquakes", "-C", str(connectors_dir), "-p", "cloud"],
        env={"COLUMNS": "200"},
    )
    assert stream.exit_code == 0
    assert "profile:cloud" in stream.stdout and "stream:earthquakes" in stream.stdout


@pytest.mark.parametrize("selection", ["nope", "github.nope"])
def test_config_show_unknown_selection(connectors_dir: Path, selection: str) -> None:
    result = runner.invoke(app, ["config", "show", selection, "-C", str(connectors_dir)])
    assert result.exit_code != 0 and "unknown" in str(result.exception)


def test_console_entry_point_exit_codes(make_project: MakeProject, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["due", "--version"])
    with pytest.raises(SystemExit) as ok:
        run()
    assert ok.value.code == 0
    root = make_project(sources={"demo.yaml": MINIMAL_SOURCE.replace("https://", "ftp://")})
    monkeypatch.setattr(sys, "argv", ["due", "config", "show", "-C", str(root)])
    with pytest.raises(SystemExit) as bad:
        run()
    assert bad.value.code == 2
    monkeypatch.setattr(sys, "argv", ["due", "config", "show", "nope", "-C", str(REPO_ROOT / "connectors")])
    with pytest.raises(SystemExit) as unknown:
        run()
    assert unknown.value.code == 2
    monkeypatch.setattr(sys, "argv", ["due", "no-such-command"])
    with pytest.raises(SystemExit) as usage:
        run()
    assert usage.value.code == 2


def test_installed_console_script() -> None:
    exe = Path(sys.executable).with_name("due.exe" if sys.platform == "win32" else "due")
    if not exe.exists():
        pytest.skip("console script not installed in this environment")
    proc = subprocess.run(
        [str(exe), "--version"], capture_output=True, text=True, encoding="utf-8", check=False
    )
    assert proc.returncode == 0 and "by Abhishek Manjunatha" in proc.stdout


class _Cp1252Stream:
    encoding = "cp1252"

    def __init__(self) -> None:
        self.reconfigured: dict[str, str] = {}

    def reconfigure(self, **kwargs: str) -> None:
        self.reconfigured = kwargs


def test_ensure_utf8_output_reconfigures_legacy_streams(monkeypatch: pytest.MonkeyPatch) -> None:
    from due.cli.main import ensure_utf8_output

    out, err = _Cp1252Stream(), _Cp1252Stream()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    ensure_utf8_output()
    assert out.reconfigured == {"encoding": "utf-8", "errors": "replace"} == err.reconfigured


def test_piped_output_with_legacy_encoding_does_not_crash(connectors_dir: Path) -> None:
    """Regression: Windows CI / Task Scheduler pipe output in cp1252; printing ✔ used to crash."""
    exe = Path(sys.executable).with_name("due.exe" if sys.platform == "win32" else "due")
    if not exe.exists():
        pytest.skip("console script not installed in this environment")
    env = {k: v for k, v in os.environ.items() if k not in {"PYTHONIOENCODING", "PYTHONUTF8"}}
    env["PYTHONUTF8"] = "0"
    proc = subprocess.run(
        [str(exe), "validate", str(connectors_dir)], capture_output=True, env=env, check=False
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    assert "✔" in proc.stdout.decode("utf-8")


def test_generated_cli_reference_is_up_to_date() -> None:
    from due.cli.reference import render_markdown

    doc = REPO_ROOT / "docs" / "reference" / "cli.md"
    text = render_markdown()
    assert doc.exists() and doc.read_text(encoding="utf-8") == text, (
        "docs/reference/cli.md is stale; regenerate with `python tools/gen_cli_reference.py`"
    )
    for name in ("run", "schedule export", "init", "query", "migrate"):  # every command is documented
        assert f"## `{name}`" in text
    assert "WindowsPath" not in text and "<class" not in text  # defaults and types are platform-neutral
