"""Per-record processing (HLD §3): key + cursor, window filter, metadata, PII, content hash.

Records otherwise land exactly as the API returned them (EL, no transforms).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

from due.sources.window import Window
from due.spec import models as m
from due.spec.loader import builtin_defaults
from due.spec.templating import _as_datetime

MISSING = object()
_MS = 1000  # due: allow-literal — definitional


def get_path(record: Mapping[str, Any], dotted: str) -> Any:
    cur: Any = record
    for part in dotted.split("."):
        if isinstance(cur, Mapping) and part in cur:
            cur = cur[part]
        else:
            return MISSING
    return cur


def parse_cursor(value: Any, cursor_type: str) -> Any:
    """Comparable cursor: datetime (UTC) for time types, int for int. Raises ValueError if unusable."""
    if value is None or value is MISSING:
        raise ValueError("missing cursor")
    if cursor_type == "int":
        return int(value)
    if cursor_type in ("epoch", "epoch_ms"):
        seconds = float(value) / (_MS if cursor_type == "epoch_ms" else 1)
        return datetime.fromtimestamp(seconds, tz=UTC)
    if isinstance(value, datetime | date | str):
        return _as_datetime(value)
    raise ValueError(f"cannot read {value!r} as {cursor_type}")


def normalise(cursor: Any) -> Any:
    """Storage form (`_due_cursor`, key index): ISO-8601 UTC string or int."""
    if isinstance(cursor, datetime):
        return cursor.astimezone(UTC).isoformat().replace("+00:00", "Z")
    return cursor


def in_window(cursor: Any, window: Window | None) -> bool:
    if window is None:
        return True
    try:
        if window.start is not None and cursor < window.start:
            return False
        return not (window.end is not None and cursor >= window.end)
    except TypeError:
        return True  # incomparable types: keep the record rather than silently drop it


def canonical_hash(payload: Mapping[str, Any]) -> str:
    text = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def record_key(record: Mapping[str, Any], primary_key: Sequence[str] | None) -> Any:
    """JSON-encoded key, MISSING when a key field is absent; None when the stream has no key."""
    if not primary_key:
        return None
    values = [get_path(record, f) for f in primary_key]
    if any(v is MISSING or v is None for v in values):
        return MISSING
    return json.dumps(values if len(values) > 1 else values[0], default=str)


# ---------------------------------------------------------------- PII (explicit field actions)


@dataclass(frozen=True)
class PiiPolicy:
    fields: Mapping[str, str]
    salt: str

    def apply(self, record: dict[str, Any]) -> dict[str, Any]:
        if not self.fields:
            return record
        settings = builtin_defaults()["internal"]["pii"]
        keep, char = int(settings["mask_keep_last"]), str(settings["mask_char"])
        for path, action in self.fields.items():
            parent, _, leaf = path.rpartition(".")
            holder = get_path(record, parent) if parent else record
            if not isinstance(holder, dict) or leaf not in holder or action == "allow":
                continue
            value = holder[leaf]
            if action == "drop":
                del holder[leaf]
            elif value is None:
                continue
            elif action == "hash":
                holder[leaf] = hashlib.sha256((self.salt + str(value)).encode("utf-8")).hexdigest()
            elif action == "mask":
                text = str(value)
                holder[leaf] = (
                    char * max(len(text) - keep, 0) + text[-keep:] if len(text) > keep else char * len(text)
                )
        return record


# ---------------------------------------------------------------- metadata columns


@dataclass(frozen=True)
class RecordContext:
    source: str
    stream: str
    partition: str | None
    window_id: str
    run_id: str
    attempt_id: str
    prefix: str

    def stamp(self, record: dict[str, Any], cursor: Any, extracted_at: str) -> dict[str, Any]:
        p = self.prefix
        record[f"{p}source"] = self.source
        record[f"{p}stream"] = self.stream
        record[f"{p}partition"] = self.partition
        record[f"{p}window"] = self.window_id
        record[f"{p}run_id"] = self.run_id
        record[f"{p}attempt_id"] = self.attempt_id
        record[f"{p}extracted_at"] = extracted_at
        record[f"{p}cursor"] = normalise(cursor) if cursor is not None else None
        return record

    def payload(self, record: Mapping[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in record.items() if not k.startswith(self.prefix)}


def stream_pii(stream: m.Stream, salt: str) -> PiiPolicy:
    return PiiPolicy(dict(stream.pii.fields), salt)
