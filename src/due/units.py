"""Human-friendly durations ("90s", "15m", "1h") and sizes ("128MB").

Unit factors are definitional facts (60 seconds per minute, 1024 bytes per KiB), not tunable
behaviour, so this module is on the ADR-011 allow-list.
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Annotated, Any

from pydantic import BeforeValidator, WithJsonSchema

_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s|m|h|d|w)\s*$", re.IGNORECASE)
_DURATION_UNITS = {
    "ms": timedelta(milliseconds=1),
    "s": timedelta(seconds=1),
    "m": timedelta(minutes=1),
    "h": timedelta(hours=1),
    "d": timedelta(days=1),
    "w": timedelta(weeks=1),
}

_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(B|KB|MB|GB|TB|KIB|MIB|GIB|TIB)?\s*$", re.IGNORECASE)
_KIB = 1024  # due: allow-literal — definitional
_SIZE_UNITS = {
    "B": 1,
    "KB": _KIB,
    "MB": _KIB**2,
    "GB": _KIB**3,
    "TB": _KIB**4,
    "KIB": _KIB,
    "MIB": _KIB**2,
    "GIB": _KIB**3,
    "TIB": _KIB**4,
}


def parse_duration(value: Any) -> timedelta:
    """Accept `timedelta`, plain seconds (int/float) or strings like `500ms`, `30s`, `15m`, `2h`, `7d`."""
    if isinstance(value, timedelta):
        return value
    if isinstance(value, bool):
        raise ValueError("expected a duration like '30s', '15m' or '1h'")
    if isinstance(value, int | float):
        if value < 0:
            raise ValueError("duration must not be negative")
        return timedelta(seconds=value)
    if isinstance(value, str):
        m = _DURATION_RE.match(value)
        if m:
            return _DURATION_UNITS[m.group(2).lower()] * float(m.group(1))
    raise ValueError(f"invalid duration {value!r}; use e.g. '500ms', '30s', '15m', '1h', '7d'")


def parse_size(value: Any) -> int:
    """Accept bytes as int, or strings like `512KB`, `128MB`, `1GiB` (KB/MB/GB are 1024-based)."""
    if isinstance(value, bool):
        raise ValueError("expected a size like '128MB'")
    if isinstance(value, int):
        if value < 0:
            raise ValueError("size must not be negative")
        return value
    if isinstance(value, str):
        m = _SIZE_RE.match(value)
        if m:
            return int(float(m.group(1)) * _SIZE_UNITS[(m.group(2) or "B").upper()])
    raise ValueError(f"invalid size {value!r}; use e.g. '512KB', '128MB', '1GB'")


def format_seconds(seconds: float) -> str:
    """95.2 -> '1m 35s'; 3725 -> '1h 2m'; 4.0 -> '4s' (for people, not for specs)."""
    td = timedelta(seconds=round(seconds))
    hours, rest = divmod(td, timedelta(hours=1))
    minutes, rest = divmod(rest, timedelta(minutes=1))
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m {rest.seconds}s" if minutes else f"{rest.seconds}s"


def format_duration(td: timedelta) -> str:
    """Compact rendering used by `due config show`."""
    total = td.total_seconds()
    for unit in ("w", "d", "h", "m", "s"):
        size = _DURATION_UNITS[unit].total_seconds()
        if total >= size and total % size == 0:
            return f"{int(total // size)}{unit}"
    return f"{total}s"


# JSON Schema says what users actually write ("15m", "128MB"), not pydantic's ISO-8601 default.
Duration = Annotated[
    timedelta,
    BeforeValidator(parse_duration),
    WithJsonSchema({"type": ["string", "number"], "description": "duration, e.g. 30s, 15m, 1h, 7d"}),
]
ByteSize = Annotated[
    int,
    BeforeValidator(parse_size),
    WithJsonSchema({"type": ["string", "integer"], "description": "size, e.g. 512KB, 128MB"}),
]
