"""Lookback key index (G4, LLD §4.4 incl. the R1-01 rerun fix).

Rows: {k: key, h: content-hash prefix, c: normalised cursor, s: window seq}. A window only consults
rows landed by EARLIER windows (s < seq), so re-running a window never mistakes its own previous
output for duplicates. Committing replaces the window's own rows and prunes rows older than the
lookback overlap.
"""

from __future__ import annotations

import gzip
import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Literal

from due.lake.store import Store

Op = Literal["insert", "update", "skip"]


@dataclass
class KeyIndex:
    store: Store
    path: str
    seq: int
    rows: list[dict[str, object]] = field(default_factory=list)
    _earlier: dict[str, str] = field(default_factory=dict)
    landed: dict[str, tuple[str, object]] = field(default_factory=dict)
    _stored: set[str] = field(default_factory=set)
    _stored_keys: set[str] = field(default_factory=set)

    @classmethod
    def load(cls, store: Store, path: str, seq: int) -> KeyIndex:
        raw = store.read_bytes(path)
        text = gzip.decompress(raw).decode("utf-8") if raw else ""
        rows: list[dict[str, object]] = [json.loads(line) for line in text.splitlines() if line.strip()]
        index = cls(store, path, seq, rows)
        for row in rows:  # rows are appended in seq order, so later windows overwrite earlier ones
            if isinstance(row.get("s"), int) and int(row["s"]) < seq:  # type: ignore[call-overload]
                index._earlier[str(row["k"])] = str(row["h"])
        return index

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
        self.landed[key] = (digest, cursor)

    def save(self, keep_from: object | None) -> None:
        """Replace this window's rows, drop rows older than `keep_from` (the overlap start)."""
        kept = [r for r in self.rows if r.get("s") != self.seq and _keep(r.get("c"), keep_from)]
        kept += [{"k": k, "h": h, "c": c, "s": self.seq} for k, (h, c) in self.landed.items()]
        lines = "".join(json.dumps(row, default=str, separators=(",", ":")) + "\n" for row in kept)
        self.store.write_bytes(self.path, gzip.compress(lines.encode("utf-8")))

    def __len__(self) -> int:
        return len(self._earlier)


def _keep(cursor: object, keep_from: object | None) -> bool:
    if keep_from is None or cursor is None:
        return True
    try:
        return bool(cursor >= keep_from)  # type: ignore[operator]
    except TypeError:
        return True


def keys_of(rows: Iterable[dict[str, object]]) -> set[str]:
    return {str(r["k"]) for r in rows}
