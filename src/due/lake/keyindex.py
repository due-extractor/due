"""Lookback key index (G4, LLD §4.4 incl. the R1-01 rerun fix).

Rows: {k: key, h: content-hash prefix, c: normalised cursor, s: window seq}. A window only consults
rows landed by EARLIER windows (s < seq), so re-running a window never mistakes its own previous
output for duplicates. Committing replaces the window's own rows and prunes rows older than the
lookback overlap.

Memory stays bounded (NFR2): the earlier-window lookup is a `SpillMap` (SQLite past
`engine.keyindex_memory_rows`), the stored file is kept compressed and streamed when saving, and the
window's own landed keys are read from the attempt's dedup map instead of being copied.
"""

from __future__ import annotations

import gzip
import io
import json
import tempfile
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from due.lake.store import Store
from due.run.spill import SpillMap, unpack

Op = Literal["insert", "update", "skip"]


class Landed(Protocol):
    def items(self) -> Iterable[tuple[str, Any]]: ...


def _rows(raw: bytes | None) -> Iterator[dict[str, object]]:
    if not raw:
        return
    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as lines:
        for line in lines:
            if line.strip():
                yield json.loads(line)


@dataclass
class KeyIndex:
    store: Store
    path: str
    seq: int
    _earlier: SpillMap
    _raw: bytes | None = None
    landed: Landed = field(default_factory=dict)
    """key -> pack(hash prefix, cursor) landed by this window (the runner points it at its dedup map)."""
    _stored: set[str] = field(default_factory=set)
    _stored_keys: set[str] = field(default_factory=set)

    @classmethod
    def load(cls, store: Store, path: str, seq: int, earlier: SpillMap | None = None) -> KeyIndex:
        """`earlier` holds the lookup (pass one bounded by `engine.keyindex_memory_rows`)."""
        if earlier is None:
            folder = Path(tempfile.gettempdir()) / f"due-keyindex-{uuid.uuid4().hex}"  # made only on spill
            earlier = SpillMap(_default_limit(), folder, "keyindex")
        raw = store.read_bytes(path)
        for row in _rows(raw):  # rows are appended in seq order, so later windows overwrite earlier ones
            if isinstance(row.get("s"), int) and int(row["s"]) < seq:  # type: ignore[call-overload]
                earlier.put(str(row["k"]), str(row["h"]))
        return cls(store, path, seq, earlier, raw)

    def add_stored(self, key: str | None, digest: str) -> None:
        """A record already in the lake (backfills, LLD §4.4): an identical one is skipped, not re-landed."""
        self._stored.add(digest)
        if key is not None:
            self._stored_keys.add(key)

    def classify(self, key: str, digest: str) -> Op:
        """`digest` must be truncated like the stored prefixes (internal.lake.key_hash_chars)."""
        if digest in self._stored:
            return "skip"
        previous = self._earlier.get(key)
        if previous is None:
            return "update" if key in self._stored_keys else "insert"
        return "skip" if previous == digest else "update"

    def remember(self, key: str, digest: str, cursor: object) -> None:
        if not isinstance(self.landed, dict):
            self.landed = dict(self.landed.items())
        self.landed[key] = (digest, cursor)

    def save(self, keep_from: object | None) -> None:
        """Replace this window's rows, drop rows older than `keep_from` (the overlap start)."""
        out = io.BytesIO()
        with gzip.GzipFile(fileobj=out, mode="wb") as gz:
            for row in _rows(self._raw):
                if row.get("s") != self.seq and _keep(row.get("c"), keep_from):
                    gz.write(_line(row))
            for key, value in self.landed.items():
                digest, cursor = unpack(value)
                gz.write(_line({"k": key, "h": digest, "c": cursor, "s": self.seq}))
        self.store.write_bytes(self.path, out.getvalue())

    def __len__(self) -> int:
        return len(self._earlier)


def _line(row: dict[str, object]) -> bytes:
    return (json.dumps(row, default=str, separators=(",", ":")) + "\n").encode("utf-8")


def _default_limit() -> int:
    from due.spec.loader import builtin_defaults

    return int(builtin_defaults()["internal"]["resources"]["reference"]["keyindex_rows"])


def _keep(cursor: object, keep_from: object | None) -> bool:
    if keep_from is None or cursor is None:
        return True
    try:
        return bool(cursor >= keep_from)  # type: ignore[operator]
    except TypeError:
        return True


def keys_of(rows: Iterable[dict[str, object]]) -> set[str]:
    return {str(r["k"]) for r in rows}
