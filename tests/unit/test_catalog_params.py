"""Change 7: field tags (catalog) and placeholder declarations (params)."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from due.cli import main as cli_main
from due.cli.main import app
from due.errors import ConfigError
from due.secrets import SecretResolver
from due.spec import models as m
from due.spec.catalog import catalog, find, json_schema, render_markdown, render_value
from due.spec.loader import load_project
from due.spec.params import check_environment, check_value, coerce, param_defaults
from due.spec.validate import validate
from tests.conftest import MINIMAL_SOURCE, REPO_ROOT, MakeProject

runner = CliRunner()
FIELDS_DOC = REPO_ROOT / "docs" / "design" / "SPEC_V1_FIELDS.md"


def _entry(path: str) -> object:
    hits = [e for e in catalog() if e.path == path]
    assert hits, f"{path} missing from catalog"
    return hits[0]


# ---------------------------------------------------------------- A. catalog tags


@pytest.mark.parametrize(
    ("path", "req"),
    [
        ("spec_version", "*"),
        ("name", "*"),
        ("source.name", "*"),
        ("source.base_url", "*"),
        ("streams", "*"),
        ("source.retry.max_attempts", "optional"),
        ("source.auth.type", "optional"),
        ("source.auth[bearer].token", "* when auth.type: bearer"),
        ("source.auth[api_key].in", "optional"),
        ("source.network.client_cert.cert", "* when client_cert is set"),
        ("streams.<name>.request", "* when type is rest or file"),
        ("streams.<name>.graphql.query", "* when type: graphql"),
        ("streams.<name>.incremental.cursor_field", "* when incremental is set"),
        ("streams.<name>.incremental.lookback", "optional"),
        ("streams.<name>.primary_key", "* when deletes is set"),
        ("alerts.rules[].on", "* for each rules entry"),
        ("alerts.channels.<name>[slack].webhook", "* for each channels entry and when channels.type: slack"),
        ("params.<name>.required", "optional"),
    ],
)
def test_tags(path: str, req: str) -> None:
    assert _entry(path).req == req  # type: ignore[attr-defined]


def test_defaults_types_rules_and_secrets() -> None:
    e = _entry("source.retry.max_attempts")
    assert (e.default_text, e.type, e.rule) == ("5", "integer", ">= 1")  # type: ignore[attr-defined]
    lookback = _entry("streams.<name>.incremental.lookback")
    assert (lookback.type, lookback.default_text) == ("duration", "1h")  # type: ignore[attr-defined]
    assert _entry("streams.<name>.destination.part_max_bytes").type == "size"  # type: ignore[attr-defined]
    fmt = _entry("streams.<name>.destination.format")
    assert fmt.rule == "ndjson | csv | parquet | avro"  # type: ignore[attr-defined]
    assert _entry("source.auth[bearer].token").secret  # type: ignore[attr-defined]
    assert not _entry("source.auth[basic].username").secret  # type: ignore[attr-defined]
    assert "module.path:function" in (_entry("source.auth[hook].hook").rule or "")  # type: ignore[attr-defined]
    assert "pattern" in (_entry("source.name").rule or "")  # type: ignore[attr-defined]


def test_every_field_has_a_description_and_kinds_split() -> None:
    entries = catalog()
    assert entries and all(e.description for e in entries)
    assert {e.kind for e in entries} == {"project", "source", "stream"}
    assert len(catalog("source")) < len(entries)
    assert all(e.path.startswith("streams.<name>") for e in catalog("stream"))


def test_find_accepts_star_and_variants() -> None:
    paths = [e.path for e in find("streams.*.incremental")]
    assert "streams.<name>.incremental.cursor_field" in paths
    assert any(p.startswith("source.auth[bearer]") for p in (e.path for e in find("source.auth")))
    assert find("nope.nothing") == []


def test_render_value() -> None:
    assert render_value(None) == "null (off)"
    assert render_value(True) == "true"
    assert render_value(timedelta(minutes=15)) == "15m"
    assert render_value("") == '""'
    assert render_value([]) == "[]" and render_value({}) == "{}"
    assert render_value([401]) == "[401]"


def test_json_schema_requires_only_mandatory() -> None:
    src = json_schema("source")
    assert src["required"] == ["spec_version", "source", "streams"]
    defs = src["$defs"]
    assert defs["Source"]["required"] == ["name", "base_url"]
    assert "required" not in defs["Retry"]  # all optional (defaults)
    assert defs["BearerAuth"]["required"] == ["type", "token"]  # discriminator + conditional-mandatory
    assert defs["Source"]["properties"]["base_url"]["description"].startswith("API base URL")
    assert defs["Incremental"]["properties"]["lookback"]["type"] == ["string", "number"]
    proj = json_schema("project")
    assert proj["required"] == ["spec_version", "name"]


def test_generated_field_reference_is_up_to_date() -> None:
    expected = render_markdown()
    assert FIELDS_DOC.exists(), "run: due spec fields --format markdown > docs/design/SPEC_V1_FIELDS.md"
    assert FIELDS_DOC.read_text(encoding="utf-8") == expected + "\n", (
        "SPEC_V1_FIELDS.md is stale; regenerate with `python tools/gen_field_reference.py`"
    )


def test_cli_spec_fields_and_schema(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Rich fixes the console width at import (80 cols when not a TTY, e.g. Linux CI); widen it so
    # long field paths are not folded across lines.
    monkeypatch.setattr(cli_main.out, "width", 220)
    table = runner.invoke(app, ["spec", "fields", "source.auth", "-m"])
    assert table.exit_code == 0 and "source.auth[bearer].token" in table.stdout
    md = runner.invoke(app, ["spec", "fields", "-k", "project", "-f", "markdown"])
    assert md.exit_code == 0 and "| `name` | **\\*** |" in md.stdout
    out = tmp_path / "s.json"
    schema = runner.invoke(app, ["spec", "schema", "-k", "project", "-o", str(out)])
    assert schema.exit_code == 0 and json.loads(out.read_text(encoding="utf-8"))["required"]
    stdout = runner.invoke(app, ["spec", "schema"])
    assert stdout.exit_code == 0 and '"$defs"' in stdout.stdout


@pytest.mark.parametrize(
    "args",
    [["spec", "fields", "-k", "bogus"], ["spec", "fields", "zzz"], ["spec", "fields", "-f", "xml"],
     ["spec", "schema", "-k", "stream"]],
)  # fmt: skip
def test_cli_spec_bad_options(args: list[str]) -> None:
    result = runner.invoke(app, args)
    assert result.exit_code != 0


# ---------------------------------------------------------------- B. params


def _param(**kw: object) -> m.Param:
    base: dict[str, object] = {
        "type": "string",
        "required": True,
        "default": None,
        "secret": False,
        "pattern": None,
        "allowed": None,
        "min": None,
        "max": None,
        "description": None,
    }
    base.update(kw)
    return m.Param.model_validate(base)


@pytest.mark.parametrize(
    ("kw", "raw", "ok"),
    [
        ({"type": "integer", "min": 1, "max": 10}, "5", True),
        ({"type": "integer"}, "x", False),
        ({"type": "integer", "max": 10}, "11", False),
        ({"type": "number", "min": 0.5}, "0.4", False),
        ({"type": "number"}, "abc", False),
        ({"type": "boolean"}, "Yes", True),
        ({"type": "boolean"}, "maybe", False),
        ({"type": "url"}, "https://x.test/a", True),
        ({"type": "url"}, "not a url", False),
        ({"type": "email"}, "a@b.co", True),
        ({"type": "email"}, "nope", False),
        ({"type": "duration"}, "15m", True),
        ({"type": "duration"}, "soon", False),
        ({"pattern": "^gh"}, "ghp_1", True),
        ({"pattern": "^gh"}, "xx", False),
        ({"allowed": ["eu", "us"]}, "eu", True),
        ({"allowed": ["eu", "us"]}, "apac", False),
        ({"type": "integer", "allowed": [1, 2]}, "2", True),
        ({"min": 4}, "abc", False),
        ({"max": 2}, "abc", False),
    ],
)
def test_check_value_rules(kw: dict[str, object], raw: str, ok: bool) -> None:
    assert (check_value("P", _param(**kw), raw) == []) is ok


def test_required_optional_and_secret_messages() -> None:
    assert check_value("TOKEN", _param(description="API token"), None) == [
        "${TOKEN} is required but not set: API token"
    ]
    assert check_value("OPT", _param(required=False), None) == []
    secret = check_value("S", _param(secret=True, pattern="^x"), "hunter2")
    assert secret and "hunter2" not in secret[0]
    shown = check_value("R", _param(allowed=["eu"]), "apac")
    assert "'apac'" in shown[0]
    assert coerce(_param(type="duration"), "1h") == timedelta(hours=1)


@pytest.mark.parametrize(
    ("kw", "msg"),
    [
        ({"required": True, "default": "x"}, "cannot have a default"),
        ({"pattern": "(["}, "not a valid regex"),
        ({"min": 5, "max": 1}, "min must not be greater"),
        ({"required": False, "default": "apac", "allowed": ["eu"]}, "default does not satisfy"),
    ],
)
def test_param_declaration_errors(kw: dict[str, object], msg: str) -> None:
    with pytest.raises(ValueError, match=msg):
        _param(**kw)


def test_environment_helpers() -> None:
    params = {"A": _param(), "B": _param(required=False, default="x"), "C": _param(type="integer")}
    assert check_environment(params, {"C": "7"}) == {"A": ["${A} is required but not set"]}
    assert param_defaults(params) == {"B": "x"}
    r = SecretResolver(env={}, defaults=param_defaults(params))
    assert r.resolve("${B}|${B:-inline}") == "x|inline"


PROJECT_WITH_PARAMS = """\
spec_version: 1
name: t
params:
  TOKEN: { secret: true, pattern: "^tok_" }
  REGION: { required: false, default: eu, allowed: [eu, us] }
  UNUSED: { required: false }
"""
SOURCE_WITH_REFS = MINIMAL_SOURCE.replace(
    "  base_url: https://example.test\n",
    "  base_url: https://example.test\n  auth: { type: bearer, token: '${TOKEN}' }\n"
    "  headers: { X-Region: '${REGION:-us}', X-Other: '${UNDECLARED}' }\n",
)


def test_params_load_with_defaults(make_project: MakeProject) -> None:
    root = make_project(PROJECT_WITH_PARAMS, {"demo.yaml": SOURCE_WITH_REFS})
    p = load_project(root, env={})
    assert p.project.params["TOKEN"].required and p.project.params["TOKEN"].type == "string"
    assert p.project.params["REGION"].default == "eu"
    assert p.origins[("params", "TOKEN", "required")] == "defaults"


def test_validate_reference_warnings(make_project: MakeProject) -> None:
    root = make_project(PROJECT_WITH_PARAMS, {"demo.yaml": SOURCE_WITH_REFS})
    report = validate(root, env={})
    messages = [w.message for w in report.warnings]
    assert "${UNDECLARED} is not declared in 'params'" in messages
    assert "param 'UNUSED' is declared but never used" in messages
    assert "${REGION:-us}: inline default overrides the params default" in messages
    assert not report.errors


def test_validate_check_secrets_values(make_project: MakeProject) -> None:
    root = make_project(PROJECT_WITH_PARAMS, {"demo.yaml": SOURCE_WITH_REFS})
    bad = validate(root, check_secrets=True, env={"TOKEN": "nope-secret", "REGION": "apac"})
    errors = [e.message for e in bad.errors]
    assert any("TOKEN" in e and "pattern" in e for e in errors)
    assert all("nope-secret" not in e for e in errors)  # secret never printed
    assert any("must be one of" in e for e in errors)
    good = validate(root, check_secrets=True, env={"TOKEN": "tok_1", "UNDECLARED": "x"})
    assert not good.errors
    missing = validate(root, check_secrets=True, env={})
    assert any("${TOKEN} is required but not set" in e.message for e in missing.errors)


def test_params_cannot_be_set_per_profile(make_project: MakeProject) -> None:
    root = make_project(
        "spec_version: 1\nname: t\nprofiles: { dev: { params: { X: {} } } }\n", {"demo.yaml": MINIMAL_SOURCE}
    )
    with pytest.raises(ConfigError, match="'params' cannot be set per profile"):
        load_project(root, env={})


def test_bad_param_name_and_type(make_project: MakeProject) -> None:
    root = make_project("spec_version: 1\nname: t\nparams: { 1BAD: {}, OK: { type: color } }\n",
                        {"demo.yaml": MINIMAL_SOURCE})  # fmt: skip
    with pytest.raises(ConfigError) as exc:
        load_project(root, env={})
    text = exc.value.summary()
    assert "should match pattern" in text and "Input should be" in text
