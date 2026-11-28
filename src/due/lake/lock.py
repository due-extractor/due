"""Lease lock per stream (ADR-006, LLD §4.6): overlapping runs wait or skip; stale leases expire."""

from __future__ import annotations

import os
import socket
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from due.errors import CommitConflict, LockHeld
from due.http.clock import Clock
from due.lake.store import LocalStore


def _now(clock: Clock) -> datetime:
    return datetime.fromtimestamp(clock.wall(), tz=UTC)


@dataclass
class LeaseLock:
    store: LocalStore
    path: str
    run_id: str
    ttl: timedelta
    clock: Clock
    held: bool = False
    stale_taken: bool = False

    @property
    def owner(self) -> str:
        return f"{socket.gethostname()}:{os.getpid()}"

    def _body(self) -> dict[str, str]:
        now = _now(self.clock)
        return {"owner": self.owner, "run_id": self.run_id, "acquired_at": now.isoformat(),
                "expires_at": (now + self.ttl).isoformat()}  # fmt: skip

    def try_acquire(self) -> bool:
        try:
            self.store.put_if_absent(self.path, self._body())
            self.held = True
            return True
        except CommitConflict:
            current, version = self.store.read_json(self.path)
            expires = datetime.fromisoformat(current["expires_at"]) if isinstance(current, dict) else None
            if expires is not None and expires < _now(self.clock):
                try:
                    self.store.put_if_match(self.path, self._body(), version)
                    self.held = self.stale_taken = True
                    return True
                except CommitConflict:
                    return False
            return False

    async def acquire(self, mode: str, wait_timeout: timedelta, poll: timedelta) -> None:
        if self.try_acquire():
            return
        holder, _ = self.store.read_json(self.path)
        who = holder.get("run_id") if isinstance(holder, dict) else "?"
        if mode == "skip":
            raise LockHeld(f"stream is locked by run {who}; skipping (run.lock.mode: skip)")
        deadline = self.clock.monotonic() + wait_timeout.total_seconds()
        while self.clock.monotonic() < deadline:
            await self.clock.sleep(poll.total_seconds())
            if self.try_acquire():
                return
        raise LockHeld(f"stream still locked by run {who} after {wait_timeout}")

    def renew(self) -> None:
        if not self.held:
            return
        current, version = self.store.read_json(self.path)
        if not isinstance(current, dict) or current.get("run_id") != self.run_id:
            raise LockHeld("lost the stream lock to another run; stopping without committing")
        self.store.put_if_match(self.path, self._body(), version)

    def release(self) -> None:
        if not self.held:
            return
        current, _ = self.store.read_json(self.path)
        if isinstance(current, dict) and current.get("run_id") == self.run_id:
            self.store.delete(self.path)
        self.held = False
