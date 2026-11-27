"""Placeholder (`params`) value validation (SPEC §4a, Change 7).

`check_value` validates a raw string (as it comes from the environment or `.env`) against a
`Param` declaration and returns human-readable problems. Secret values never appear in messages.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from due.units import parse_duration

if TYPE_CHECKING:
    from due.spec.models import Param

_TRUE = {"true", "1", "yes", "on"}
_FALSE = {"false", "0", "no", "off"}
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def coerce(param: Param, raw: str) -> Any:
    """Convert a raw string to the declared type; raises ValueError with a friendly message."""
    kind = param.type
    if kind == "integer":
        try:
            return int(raw.strip())
        except ValueError:
            raise ValueError("is not an integer") from None
    if kind == "number":
        try:
            return float(raw.strip())
        except ValueError:
            raise ValueError("is not a number") from None
    if kind == "boolean":
        low = raw.strip().lower()
        if low in _TRUE | _FALSE:
            return low in _TRUE
        raise ValueError("is not a boolean (true/false/yes/no/1/0)")
    if kind == "url":
        parsed = urlparse(raw)
        if not (parsed.scheme and (parsed.netloc or parsed.scheme == "file")):
            raise ValueError("is not a URL (scheme://host/…)")
        return raw
    if kind == "email":
        if not _EMAIL.match(raw):
            raise ValueError("is not an email address")
        return raw
    if kind == "duration":
        try:
            return parse_duration(raw)
        except ValueError:
            raise ValueError("is not a duration (e.g. 30s, 15m, 1h)") from None
    return raw


def check_value(name: str, param: Param, raw: str | None, *, quote: bool = False) -> list[str]:
    """Problems with `raw` for placeholder `name` (empty list = valid).

    `quote=True` includes the offending value in messages unless the param is secret.
    """
    label = f"${{{name}}}" if name != "default" else "default"
    show = quote or not param.secret
    shown = f" ({raw!r})" if show and raw is not None and not param.secret else ""
    if raw is None:
        if param.required:
            hint = f": {param.description}" if param.description else ""
            return [f"{label} is required but not set{hint}"]
        return []
    try:
        value = coerce(param, raw)
    except ValueError as exc:
        return [f"{label}{shown} {exc}"]
    problems: list[str] = []
    if param.pattern is not None and not re.match(param.pattern, raw):
        problems.append(f"{label}{shown} does not match pattern {param.pattern!r}")
    if param.allowed is not None and value not in param.allowed and raw not in map(str, param.allowed):
        problems.append(f"{label}{shown} must be one of {param.allowed}")
    measure: float = value if param.type in {"integer", "number"} else len(raw)
    unit = "" if param.type in {"integer", "number"} else " characters"
    if param.min is not None and measure < param.min:
        problems.append(f"{label}{shown} is below the minimum of {param.min:g}{unit}")
    if param.max is not None and measure > param.max:
        problems.append(f"{label}{shown} is above the maximum of {param.max:g}{unit}")
    return problems


def check_environment(params: Mapping[str, Param], env: Mapping[str, str]) -> dict[str, list[str]]:
    """Validate every declared param against `env`; returns {name: problems} for invalid ones."""
    out: dict[str, list[str]] = {}
    for name, param in params.items():
        problems = check_value(name, param, env.get(name))
        if problems:
            out[name] = problems
    return out


def param_defaults(params: Mapping[str, Param]) -> dict[str, str]:
    """Defaults usable by the secret resolver when a variable is unset."""
    return {name: str(p.default) for name, p in params.items() if p.default is not None}
