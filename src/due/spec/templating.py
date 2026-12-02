"""Runtime expressions `{{ … }}` (SPEC §0): sandboxed Jinja2, strict undefined.

Secrets never pass through here; `${…}` is resolved separately (ADR-001).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import quote, urlencode

from jinja2 import ChainableUndefined, StrictUndefined, TemplateSyntaxError, meta
from jinja2.sandbox import SandboxedEnvironment

# Names a template may reference at runtime (SPEC §0). Product contract, not tunable behaviour.
CONTEXT_ROOTS = frozenset({"window", "state", "partition", "parent", "steps", "page", "run", "var"})


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(value: Any) -> str:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return str(value.astimezone(UTC).isoformat()).replace("+00:00", "Z")
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _as_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    if isinstance(value, str):
        return _as_datetime(datetime.fromisoformat(value.replace("Z", "+00:00")))
    raise TypeError(f"cannot convert {value!r} to a timestamp")


_MS_PER_S = 1000  # due: allow-literal — definitional


def _epoch(value: Any) -> int:
    return int(_as_datetime(value).timestamp())


def _epoch_ms(value: Any) -> int:
    return int(_as_datetime(value).timestamp() * _MS_PER_S)


def _date_fmt(value: Any, fmt: str) -> str:
    return (value if isinstance(value, date) else _as_datetime(value)).strftime(fmt)


def _urlencode(value: Any) -> str:
    return urlencode(value) if isinstance(value, Mapping) else quote(str(value), safe="")


def _b64(value: Any) -> str:
    raw = value if isinstance(value, bytes) else str(value).encode()
    return base64.b64encode(raw).decode()


def _sha256(value: Any) -> str:
    return hashlib.sha256(str(value).encode()).hexdigest()


def _hmac_sha256(value: Any, key: str) -> str:
    return hmac.new(key.encode(), str(value).encode(), hashlib.sha256).hexdigest()


class TemplateEngine:
    """Renders and statically checks `{{ … }}` expressions."""

    def __init__(self, clock: Callable[[], datetime] = _utc_now) -> None:
        self._clock = clock
        env = SandboxedEnvironment(undefined=StrictUndefined, autoescape=False, keep_trailing_newline=True)
        env.globals.update(
            now=lambda: self._clock(),
            today=lambda: self._clock().date(),
            days=lambda n: timedelta(days=n),
            hours=lambda n: timedelta(hours=n),
            minutes=lambda n: timedelta(minutes=n),
        )
        env.filters.update(
            iso=_iso,
            epoch=_epoch,
            epoch_ms=_epoch_ms,
            date=_date_fmt,
            urlencode=_urlencode,
            b64=_b64,
            sha256=_sha256,
            hmac_sha256=_hmac_sha256,
        )
        self._env = env
        self._conditions = env.overlay(undefined=ChainableUndefined)

    @staticmethod
    def is_template(text: str) -> bool:
        return "{{" in text or "{%" in text

    def check(self, text: str, allowed: frozenset[str] = CONTEXT_ROOTS) -> list[str]:
        """Return problems (syntax errors, unknown variables) without rendering."""
        try:
            ast = self._env.parse(text)
        except TemplateSyntaxError as exc:
            return [f"template syntax error: {exc.message}"]
        unknown = meta.find_undeclared_variables(ast) - set(self._env.globals) - allowed
        return [
            f"unknown template variable '{name}'; available: {', '.join(sorted(allowed))}, "
            "now(), today(), days(), hours(), minutes()"
            for name in sorted(unknown)
        ]

    def evaluate(self, expression: str, context: Mapping[str, Any]) -> Any:
        """Evaluate a sandboxed condition such as `status == 'DONE'` (report polling).

        Conditions test an API response whose shape can change between calls (a status body, then the
        result it redirects to), so a field that is absent is undefined, not an error: it is false,
        compares unequal (so does a path through it, `a.b`), and `field is defined` tests for it.
        Templates stay strict.
        """
        return self._conditions.compile_expression(expression, undefined_to_none=True)(**context)

    def render(self, text: str, context: Mapping[str, Any]) -> str:
        return self._env.from_string(text).render(**context)
