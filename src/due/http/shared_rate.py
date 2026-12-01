"""One rate limit per API host for every DUE process on a machine (ADR-012 §4, `rate_limit.scope: machine`).

Parallel orchestrator tasks (Airflow LocalExecutor, cron) run separate DUE processes. Each used to enforce
the API's limit on its own, so together they went over it (429s), and a static split of the limit
wasted the shares of tables that finished early. Here every request reserves the next free slot for its
host in a small SQLite database in DUE's per-user state directory (standard library only, ADR-009);
SQLite's locking makes the reservation atomic across processes.

The schedule is GCRA (the generic cell rate algorithm): one request every 1/rate seconds, with up to
`burst` requests at once, exactly like a token bucket of capacity `burst`. Server back-off signals
(Retry-After, X-RateLimit-*) are shared too: a hold set by one process delays all of them.

Wall-clock time is used because monotonic clocks are not comparable across processes.
"""

from __future__ import annotations

import logging
import os
import random
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

log = logging.getLogger("due.http")
T = TypeVar("T")


def _transient(exc: sqlite3.Error) -> bool:
    """'database is locked' / 'busy': another process holds the file for a moment; try again."""
    text = str(exc).lower()
    return isinstance(exc, sqlite3.OperationalError) and ("locked" in text or "busy" in text)


_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS slots ("
    " host TEXT PRIMARY KEY, tat REAL NOT NULL, hold REAL NOT NULL DEFAULT 0) WITHOUT ROWID"
)


def state_dir() -> Path:
    """Where DUE keeps machine-local state: `DUE_STATE_DIR`, else `~/.cache/due` (per user)."""
    configured = os.environ.get("DUE_STATE_DIR")
    return Path(configured) if configured else Path.home() / ".cache" / "due"


class SharedSlots:
    """Request slots for one API host, shared by every process that opens the same file."""

    def __init__(self, host: str, path: Path | None = None, timeout_s: float | None = None) -> None:
        self.host = host
        self.path = path or state_dir() / "rate-slots.sqlite"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        from due.spec.loader import builtin_defaults
        from due.units import parse_duration

        http = builtin_defaults()["internal"]["http"]
        if timeout_s is None:
            timeout_s = parse_duration(http["shared_rate_lock_timeout"]).total_seconds()
        self.timeout_s = timeout_s
        self._pause = parse_duration(http["shared_rate_retry_pause"]).total_seconds()
        self._db = self._retry(self._open)

    def _open(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=self.timeout_s, isolation_level=None)
        try:
            # switching to WAL needs a moment of exclusive access: when several processes create the
            # file at once, SQLite may answer "locked" without waiting (found in CI); _retry handles it
            db.execute("PRAGMA journal_mode = WAL")  # readers never block the writer
            db.execute(_SCHEMA)
        except BaseException:
            db.close()
            raise
        return db

    def _retry(self, attempt: Callable[[], T]) -> T:
        """Run `attempt`, retrying transient lock errors (short random pause) until the lock timeout."""
        deadline = time.monotonic() + self.timeout_s
        while True:
            try:
                return attempt()
            except sqlite3.Error as exc:
                if not _transient(exc) or time.monotonic() >= deadline:
                    raise
                time.sleep(self._pause * (1 + random.random()))

    def reserve(self, now: float, rate: float | None, burst: float) -> float:
        """Reserve the next slot; returns the seconds to wait before sending (0 = send now)."""
        return self._retry(lambda: self._reserve(now, rate, burst))

    def _reserve(self, now: float, rate: float | None, burst: float) -> float:
        db = self._db
        db.execute("BEGIN IMMEDIATE")  # one writer at a time across processes
        try:
            row = db.execute("SELECT tat, hold FROM slots WHERE host = ?", (self.host,)).fetchone()
            tat, hold = (row[0], row[1]) if row else (now, 0.0)
            start = max(now, hold)
            if rate:
                interval = 1.0 / rate
                tolerance = max(burst - 1.0, 0.0) * interval
                start = max(start, tat - tolerance)  # the next slot the schedule allows
                tat = max(tat, start) + interval
            db.execute(
                "INSERT INTO slots (host, tat, hold) VALUES (?, ?, ?) "
                "ON CONFLICT (host) DO UPDATE SET tat = excluded.tat",
                (self.host, tat, hold),
            )
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise
        return max(0.0, start - now)

    def hold_until(self, until: float) -> None:
        """Every process waits until `until` (a server said so: Retry-After, X-RateLimit-Reset)."""
        self._retry(lambda: self._hold(until))

    def _hold(self, until: float) -> None:
        self._db.execute(
            "INSERT INTO slots (host, tat, hold) VALUES (?, ?, ?) "
            "ON CONFLICT (host) DO UPDATE SET hold = max(hold, excluded.hold)",
            (self.host, until, until),
        )

    def close(self) -> None:
        self._db.close()


def open_shared(host: str) -> SharedSlots | None:
    """The machine-wide slots for `host`, or None (process-local limiting) if they can't be used."""
    try:
        return SharedSlots(host)
    except (OSError, sqlite3.Error) as exc:
        log.warning("shared rate limit unavailable (%s); limiting per process for %s", exc, host)
        return None
