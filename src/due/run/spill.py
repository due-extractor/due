"""A string-keyed map that moves to a temporary SQLite file once it grows past a limit (ADR-003).

Used for deduplication within an attempt (`engine.dedup_memory_records`) and for the lookback key
index (`engine.keyindex_memory_rows`), so memory stays bounded (NFR2: 1M records under 200 MB)
whatever the record count. Values must be JSON-serialisable; they are stored as JSON text once spilled.
Standard library only (ADR-009). The file lives in the attempt's local staging folder, which the
runner deletes when the unit ends.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any


class SpillMap:
    def __init__(self, limit: int, folder: Path, name: str, *, track_dirty: bool = False) -> None:
        self.limit, self.folder, self.name = limit, folder, name
        self._memory: dict[str, Any] = {}
        self._db: sqlite3.Connection | None = None
        self._size = 0
        self._track = track_dirty
        self._dirty: dict[str, Any] = {}

    @property
    def path(self) -> Path:
        return self.folder / f"{self.name}.spill.sqlite"

    @property
    def spilled(self) -> bool:
        return self._db is not None

    def __len__(self) -> int:
        return len(self._memory) if self._db is None else self._size

    def get(self, key: str) -> Any:
        if self._db is None:
            return self._memory.get(key)
        row = self._db.execute("SELECT v FROM m WHERE k = ?", (key,)).fetchone()
        return None if row is None else json.loads(row[0])

    def put(self, key: str, value: Any) -> None:
        if self._track:
            self._dirty[key] = value
        if self._db is None:
            self._memory[key] = value
            if len(self._memory) > self.limit:
                self._spill()
            return
        text = json.dumps(value, default=str)
        if self._db.execute("INSERT OR IGNORE INTO m (k, v) VALUES (?, ?)", (key, text)).rowcount:
            self._size += 1
        else:
            self._db.execute("UPDATE m SET v = ? WHERE k = ?", (text, key))

    def spill_now(self) -> None:
        """Move to disk now, whatever the limit (memory pressure, ADR-012 §2)."""
        if self._db is None and self._memory:
            self._spill()

    def _spill(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path)
        db.execute("PRAGMA journal_mode = OFF")  # a scratch file: no durability needed
        db.execute("PRAGMA synchronous = OFF")
        db.execute("CREATE TABLE m (k TEXT PRIMARY KEY, v TEXT NOT NULL) WITHOUT ROWID")
        db.executemany(
            "INSERT INTO m (k, v) VALUES (?, ?)",
            ((k, json.dumps(v, default=str)) for k, v in self._memory.items()),
        )
        self._db, self._size, self._memory = db, len(self._memory), {}

    def items(self) -> Iterator[tuple[str, Any]]:
        if self._db is None:
            yield from list(self._memory.items())
            return
        for key, value in self._db.execute("SELECT k, v FROM m"):
            yield key, json.loads(value)

    def take_dirty(self) -> dict[str, Any]:
        """Entries written since the last call (only when created with `track_dirty=True`)."""
        dirty, self._dirty = self._dirty, {}
        return dirty

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None
            self.path.unlink(missing_ok=True)


def pack(digest: str, cursor: Any) -> Any:
    """A dedup/key-index value: the hash prefix alone when there is no cursor (most full-refresh
    streams), which saves about a third of the memory per key; `[prefix, cursor]` otherwise."""
    return digest if cursor is None else [digest, cursor]


def unpack(value: Any) -> tuple[str, Any]:
    """(hash prefix, cursor) from `pack()`, or from the `[prefix, cursor]` lists of 0.9 checkpoints."""
    if isinstance(value, str):
        return value, None
    return str(value[0]), value[1]
