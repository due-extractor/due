from __future__ import annotations

import builtins
import sys
import types
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from due.errors import MissingExtra, SecretError
from due.secrets import SecretResolver, find_refs, parse_ref, redact
from due.secrets.dotenv import parse_dotenv, read_dotenv
from due.spec.templating import TemplateEngine

# ---------------------------------------------------------------- refs


def test_parse_ref_forms() -> None:
    assert parse_ref("TOKEN").provider == "env"
    ref = parse_ref("REGION:-eu")
    assert (ref.name, ref.default) == ("REGION", "eu")
    assert parse_ref("keyring:due/github").name == "due/github"
    aws = parse_ref("aws-sm:prod/api#token")
    assert (aws.provider, aws.name, aws.key) == ("aws-sm", "prod/api", "token")
    assert parse_ref("gcp-sm:projects/p/secrets/s").provider == "gcp-sm"
    assert parse_ref("azure-kv:vault/name").provider == "azure-kv"


@pytest.mark.parametrize(
    "body",
    ["bad-name", "vault:x", "keyring:noslash", "azure-kv:onlyvault", "gcp-sm:secrets/s", "aws-sm:"],
)
def test_parse_ref_errors(body: str) -> None:
    with pytest.raises(SecretError):
        parse_ref(body)


def test_find_refs_in_text() -> None:
    refs = find_refs("Bearer ${TOKEN} and ${keyring:svc/u}")
    assert [r.raw for r in refs] == ["${TOKEN}", "${keyring:svc/u}"]


# ---------------------------------------------------------------- resolver


def test_resolver_env_dotenv_and_defaults(tmp_path: Path) -> None:
    dotenv = tmp_path / ".env"
    dotenv.write_text('A=from_dotenv\nB="quoted # not comment"\n', encoding="utf-8")
    r = SecretResolver(env={"A": "from_env"}, dotenv=dotenv)
    assert r.resolve("x=${A} y=${B} z=${C:-dflt}") == "x=from_env y=quoted # not comment z=dflt"
    assert r.resolved_values  # cached for redaction
    with pytest.raises(SecretError, match="MISSING"):
        r.resolve("${MISSING}")


def test_resolver_custom_provider_and_cache() -> None:
    calls: list[str] = []

    def fake(ref: Any) -> str:
        calls.append(ref.name)
        return "s3cr3t"

    r = SecretResolver(env={}, providers={"keyring": fake})
    assert r.resolve("${keyring:a/b}-${keyring:a/b}") == "s3cr3t-s3cr3t"
    assert calls == ["a/b"]
    assert r.is_available(parse_ref("keyring:a/b"))
    assert not r.is_available(parse_ref("NOPE"))


def test_missing_extra_for_keyring(monkeypatch: pytest.MonkeyPatch) -> None:
    real_import = builtins.__import__

    def blocked(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "keyring":
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked)
    with pytest.raises(MissingExtra, match=r"due-extractor\[keyring\]"):
        SecretResolver(env={}).resolve("${keyring:svc/user}")


def test_aws_provider_with_json_key(monkeypatch: pytest.MonkeyPatch) -> None:
    class Client:
        def get_secret_value(self, SecretId: str) -> dict[str, str]:
            return {"SecretString": '{"token": "abc"}'}

    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=lambda _: Client()))
    r = SecretResolver(env={})
    assert r.resolve("${aws-sm:prod/api#token}") == "abc"
    with pytest.raises(SecretError, match="no field"):
        SecretResolver(env={}).resolve("${aws-sm:prod/api#missing}")


def test_redact_longest_first() -> None:
    assert redact("token abc123 and abc", ["abc", "abc123", ""]) == "token *** and ***"


def test_dotenv_parser() -> None:
    parsed = parse_dotenv("# c\nexport A=1\nB = two # trailing\nC='lit $X'\nD=\"a\\nb\"\nnot a line\n")
    assert parsed == {"A": "1", "B": "two", "C": "lit $X", "D": "a\nb"}
    assert read_dotenv(Path("definitely-missing.env")) == {}


# ---------------------------------------------------------------- templating

FIXED = datetime(2026, 11, 27, 6, 30, tzinfo=UTC)


def engine() -> TemplateEngine:
    return TemplateEngine(clock=lambda: FIXED)


def test_render_functions_and_filters() -> None:
    e = engine()
    assert e.render("{{ (today() - days(30)) | date('%Y-%m-%d') }}", {}) == "2026-10-28"
    assert e.render("{{ now() | iso }}", {}) == "2026-11-27T06:30:00Z"
    assert (
        e.render("{{ window.start | epoch }}", {"window": {"start": "2026-11-27T00:00:00Z"}}) == "1795737600"
    )
    assert e.render("{{ '2026-11-27' | epoch_ms }}", {}) == "1795737600000"
    assert e.render("{{ {'a': 'x y'} | urlencode }}", {}) == "a=x+y"
    assert e.render("{{ 'a/b' | urlencode }}", {}) == "a%2Fb"
    assert e.render("{{ 'hi' | b64 }}", {}) == "aGk="
    assert len(e.render("{{ 'x' | sha256 }}", {})) == 64
    assert len(e.render("{{ 'x' | hmac_sha256('k') }}", {})) == 64
    assert (
        e.render("{{ partition.repo }}/{{ var.org }}", {"partition": {"repo": "r"}, "var": {"org": "o"}})
        == "r/o"
    )


def test_check_reports_unknown_vars_and_syntax() -> None:
    e = engine()
    assert e.check("{{ window.start }} {{ today() }}") == []
    assert "unknown template variable 'secret'" in e.check("{{ secret }}")[0]
    assert "syntax error" in e.check("{{ unclosed ")[0]
    assert not e.is_template("plain") and e.is_template("{{ x }}")


def test_sandbox_blocks_dunder_access() -> None:
    from jinja2.exceptions import SecurityError

    with pytest.raises(SecurityError):
        engine().render("{{ ''.__class__.__mro__ }}", {})
