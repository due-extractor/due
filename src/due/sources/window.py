"""Windows, incremental request parameters and matrix partitions (SPEC §3.5–3.6, ADR-002).

The planner (M4) freezes windows into a RunPlan; until then `initial_window` builds the first
window for previews. Window ids follow LLD §4.1: `20261127T050000Z_20261127T060000Z`.
"""

from __future__ import annotations

import itertools
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from due.spec import models as m
from due.spec.templating import TemplateEngine, _as_datetime

_ID_FMT = "%Y%m%dT%H%M%SZ"
_DATE_FMT_RE = re.compile(r"^date\('(.+)'\)$")
_MS_PER_S = 1000  # due: allow-literal — definitional


@dataclass(frozen=True)
class Window:
    start: Any  # datetime | int | None
    end: Any  # datetime | int | None
    kind: str = "incremental"
    fixed_id: str | None = None  # retry of a full/snapshot window keeps its original id

    @property
    def id(self) -> str:
        if self.fixed_id:
            return self.fixed_id

        def part(v: Any) -> str:
            if isinstance(v, datetime):
                return v.astimezone(UTC).strftime(_ID_FMT)
            return "open" if v is None else str(v)

        return f"{part(self.start)}_{part(self.end)}"

    def as_context(self) -> dict[str, Any]:
        return {"start": self.start, "end": self.end, "id": self.id, "kind": self.kind}


def _coerce_start(value: Any, cursor_type: str) -> Any:
    if value is None or cursor_type == "int":
        return int(value) if isinstance(value, str) and value.isdigit() else value
    if isinstance(value, datetime | date | str):
        return _as_datetime(value)
    if isinstance(value, int | float) and cursor_type in ("epoch", "epoch_ms"):
        seconds = value / _MS_PER_S if cursor_type == "epoch_ms" else value
        return datetime.fromtimestamp(seconds, tz=UTC)
    return value


def initial_window(stream: m.Stream, engine: TemplateEngine, now: datetime) -> Window | None:
    """First window for an incremental stream: [incremental.start, now − safety_lag)."""
    inc = stream.incremental
    if inc is None:
        return None
    start: Any = inc.start
    if isinstance(start, str) and engine.is_template(start):
        start = engine.render(start, {})
    start = _coerce_start(start, inc.cursor_type)
    end: Any = None if inc.cursor_type == "int" else now - inc.safety_lag
    return Window(start, end)


def slices(window: Window, size: timedelta | None) -> list[Window]:
    """Split a time window into consecutive slices of `size` (time_window paginator)."""
    if size is None or not isinstance(window.start, datetime) or not isinstance(window.end, datetime):
        return [window]
    out, cur = [], window.start
    while cur < window.end:
        nxt = min(cur + size, window.end)
        out.append(Window(cur, nxt, "time_slice"))
        cur = nxt
    return out or [window]


def format_cursor(value: Any, fmt: str) -> Any:
    """Render a window bound for a request parameter (`incremental.param_format`)."""
    if value is None:
        return None
    if not isinstance(value, datetime | date):
        return value
    match = _DATE_FMT_RE.match(fmt)
    if match:
        return value.strftime(match.group(1))
    if fmt == "epoch":
        return int(_as_datetime(value).timestamp())
    if fmt == "epoch_ms":
        return int(_as_datetime(value).timestamp() * _MS_PER_S)
    return _as_datetime(value).astimezone(UTC).isoformat().replace("+00:00", "Z")


def incremental_params(stream: m.Stream, window: Window | None) -> dict[str, Any]:
    inc = stream.incremental
    if inc is None or window is None:
        return {}
    out: dict[str, Any] = {}
    if inc.param and window.start is not None:
        out[inc.param] = format_cursor(window.start, inc.param_format)
    if inc.end_param and window.end is not None:
        out[inc.end_param] = format_cursor(window.end, inc.param_format)
    return out


# ---------------------------------------------------------------- matrix partitions

_SLUG_UNSAFE = re.compile(r"[^a-z0-9._-]+")


def partitions(stream: m.Stream) -> list[dict[str, Any]]:
    """Cartesian product of `matrix` values; one empty partition when there is no matrix."""
    if not stream.matrix:
        return [{}]
    keys = list(stream.matrix)
    return [dict(zip(keys, combo, strict=True)) for combo in itertools.product(*stream.matrix.values())]


def partition_slug(values: Mapping[str, Any]) -> str | None:
    """`{"repo": "python/cpython"}` → `repo=python__cpython` (safe as a lake folder name)."""
    if not values:
        return None

    def clean(v: Any) -> str:
        return _SLUG_UNSAFE.sub("_", str(v).lower().replace("/", "__")).strip("_") or "_"

    return ",".join(f"{clean(k)}={clean(v)}" for k, v in values.items())
