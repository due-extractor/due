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

from due.lake.store import LocalStore

Op = Literal["insert", "update", "skip"]


@dataclass
class KeyIndex:
    store: LocalStore
    path: str
    seq: int
    rows: list[dict[str, object]] = field(default_factory=list)
    _earlier: dict[str, str] = field(default_factory=dict)
    landed: dict[str, tuple[str, object]] = field(default_factory=dict)

    @classmethod
    def load(cls, store: LocalStore, path: str, seq: int) -> KeyIndex:
        rows: list[dict[str, object]] = []
        file = store.path(path)
        if file.exists():
            with gzip.open(file, "rt", encoding="utf-8") as fh:
                rows = [json.loads(line) for line in fh if line.strip()]
        index = cls(store, path, seq, rows)
        for row in rows:  # rows are appended in seq order, so later windows overwrite earlier ones
            if isinstance(row.get("s"), int) and int(row["s"]) < seq:  # type: ignore[call-overload]
                index._earlier[str(row["k"])] = str(row["h"])
        return index

    def classify(self, key: str, digest: str) -> Op:
        """`digest` must be truncated like the stored prefixes (internal.lake.key_hash_chars)."""
        previous = self._earlier.get(key)
        if previous is None:
            return "insert"
        return "skip" if previous == digest else "update"

    def remember(self, key: str, digest: str, cursor: object) -> None:
        self.landed[key] = (digest, cursor)

    def save(self, keep_from: object | None) -> None:
        """Replace this window's rows, drop rows older than `keep_from` (the overlap start)."""
        kept = [r for r in self.rows if r.get("s") != self.seq and _keep(r.get("c"), keep_from)]
        kept += [{"k": k, "h": h, "c": c, "s": self.seq} for k, (h, c) in self.landed.items()]
        file = self.store.path(self.path)
        file.parent.mkdir(parents=True, exist_ok=True)
        tmp = file.with_name(file.name + ".tmp")
        with gzip.open(tmp, "wt", encoding="utf-8") as fh:
            for row in kept:
                fh.write(json.dumps(row, default=str, separators=(",", ":")) + "\n")
        tmp.replace(file)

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
