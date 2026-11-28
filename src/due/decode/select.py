"""Record selection for JSON-like bodies (JMESPath) and record normalisation (SPEC §3.4)."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from typing import Any

import jmespath
from jmespath.exceptions import JMESPathError

from due.errors import DecodeError
from due.spec.loader import builtin_defaults

WHOLE_BODY = "$"


def auto_keys() -> list[str]:
    return list(builtin_defaults()["internal"]["extract"]["auto_record_keys"])


def select_json(body: Any, records: str | None) -> Any:
    """Apply the stream's `records` selector to a decoded JSON body."""
    if records == WHOLE_BODY:
        return body
    if records:
        try:
            return jmespath.search(records, body)
        except JMESPathError as exc:
            raise DecodeError(f"invalid records selector {records!r}: {exc}") from exc
    return auto_detect(body)


def auto_detect(body: Any) -> Any:
    """Find the record list when `records` is omitted: a bare list, or a list under a known key."""
    if isinstance(body, list) or not isinstance(body, dict):
        return body
    for key in auto_keys():
        value = body.get(key)
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            for inner in auto_keys():
                if isinstance(value.get(inner), list):
                    return value[inner]
    return body


def normalize(selected: Any, scalar_field: str) -> Iterator[dict[str, Any]]:
    """Turn a selection into records: objects as-is, scalars wrapped as {scalar_field: value}."""
    if selected is None:
        return
    items: Iterable[Any] = selected if isinstance(selected, list) else [selected]
    if not isinstance(selected, list) and not isinstance(selected, dict) and _is_iterator(selected):
        items = selected
    for item in items:
        if isinstance(item, dict):
            yield item
        elif item is not None:
            yield {scalar_field: item}


def _is_iterator(value: Any) -> bool:
    return hasattr(value, "__next__")
