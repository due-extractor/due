"""Token-bucket rate limiting plus adaptive pauses from server signals (LLD §4.7).

Adaptive signals:
  * `Retry-After` (seconds or HTTP date) on any response
  * `X-RateLimit-Remaining` / `X-RateLimit-Reset` (+ `X-RateLimit-Limit`), e.g. GitHub
  * a body field holding "wait N seconds" (e.g. Stack Exchange `backoff`)
"""

from __future__ import annotations

import asyncio
import logging
import math
import sqlite3
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import Any

import jmespath

from due.http.clock import Clock
from due.http.shared_rate import SharedSlots

log = logging.getLogger("due.http")

_RESET_EPOCH_THRESHOLD = 1_000_000_000  # due: allow-literal — values above this are epoch seconds


def parse_retry_after(value: str | None, now_wall: float) -> float | None:
    """Seconds to wait from a Retry-After header (delta-seconds or HTTP-date)."""
    if value is None:
        return None
    value = value.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        return max(0.0, parsedate_to_datetime(value).timestamp() - now_wall)
    except (TypeError, ValueError, IndexError):
        return None


def parse_reset(value: str | None, now_wall: float) -> float | None:
    """Seconds until an X-RateLimit-Reset (epoch seconds, or a delta for some APIs)."""
    if value is None:
        return None
    try:
        raw = float(value)
    except ValueError:
        return None
    return max(0.0, raw - now_wall) if raw > _RESET_EPOCH_THRESHOLD else max(0.0, raw)


def requested_wait(headers: Any, now_wall: float) -> float | None:
    """What the server asked for, uncapped: `Retry-After`, else the time until `X-RateLimit-Reset`
    when no requests remain (GitHub's style). None when the response says nothing."""
    retry_after = parse_retry_after(headers.get("retry-after"), now_wall)
    if retry_after is not None:
        return retry_after
    try:
        exhausted = float(headers.get("x-ratelimit-remaining", "nan")) <= 0
    except ValueError:
        return None
    return parse_reset(headers.get("x-ratelimit-reset"), now_wall) if exhausted else None


def default_burst(rate: float | None, burst: int | None, ratio: float) -> int | None:
    """The burst to use: the configured one, else `ratio` of the rate (at least 1).

    A burst equal to the API's own bucket leaves no margin: the API starts counting when the first
    (slower, new-connection) request arrives, so the warm requests after it arrive early by its clock
    and a few are rejected. Half the rate removed them at the same speed (ADR-012, stage 6).
    """
    if burst is not None or rate is None:
        return burst
    return max(1, math.ceil(rate * ratio))


@dataclass
class RateLimiter:
    """Async token bucket (`rate` tokens/second, `burst` capacity) with a shared hold-until time."""

    rate: float | None
    burst: int | None
    adaptive: bool
    remaining_fraction: float
    max_wait: float
    backoff_field: str | None = None
    clock: Clock = field(default_factory=Clock)
    _tokens: float = 0.0
    _updated: float | None = None
    _hold_until: float = 0.0
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    shared: SharedSlots | None = None
    """Machine-wide slots for this host (rate_limit.scope: machine); None = this process only."""
    waits: list[float] = field(default_factory=list)

    @property
    def capacity(self) -> float:
        if self.rate is None:
            return 0.0
        return float(self.burst) if self.burst is not None else max(self.rate, 1.0)

    async def acquire(self) -> None:
        async with self._lock:
            if self.shared is not None and await self._acquire_shared():
                return
            now = self.clock.monotonic()
            if self._hold_until > now:
                await self._wait(self._hold_until - now)
            if self.rate is None:
                return
            now = self.clock.monotonic()
            if self._updated is None:
                self._tokens, self._updated = self.capacity, now
            self._tokens = min(self.capacity, self._tokens + (now - self._updated) * self.rate)
            self._updated = now
            if self._tokens < 1.0:
                await self._wait((1.0 - self._tokens) / self.rate)
                self._tokens, self._updated = 1.0, self.clock.monotonic()
            self._tokens -= 1.0

    async def _acquire_shared(self) -> bool:
        """Reserve this request's slot across every DUE process; False = fall back to local limiting."""
        assert self.shared is not None
        try:
            wait = self.shared.reserve(self.clock.wall(), self.rate, max(self.capacity, 1.0))
        except sqlite3.Error as exc:
            log.warning("shared rate limit failed (%s); limiting per process from now on", exc)
            self.shared.close()
            self.shared = None
            return False
        local_hold = self._hold_until - self.clock.monotonic()
        await self._wait(max(wait, local_hold))
        return True

    async def _wait(self, seconds: float) -> None:
        seconds = min(seconds, self.max_wait)
        if seconds > 0:
            self.waits.append(seconds)
            await self.clock.sleep(seconds)

    def hold(self, seconds: float) -> None:
        """Make every request wait at least `seconds` from now."""
        until = self.clock.monotonic() + min(max(seconds, 0.0), self.max_wait)
        self._hold_until = max(self._hold_until, until)
        if self.shared is not None:  # every process on this machine waits too
            try:
                self.shared.hold_until(self.clock.wall() + min(max(seconds, 0.0), self.max_wait))
            except sqlite3.Error as exc:
                log.warning("shared rate hold failed: %s", exc)

    def observe(self, headers: Any, body: Any = None) -> float | None:
        """Apply adaptive signals from a response; returns the hold applied (seconds) or None."""
        if not self.adaptive:
            return None
        wall = self.clock.wall()
        candidates: list[float] = []
        retry_after = parse_retry_after(headers.get("retry-after"), wall)
        if retry_after is not None:
            candidates.append(retry_after)
        remaining, limit = headers.get("x-ratelimit-remaining"), headers.get("x-ratelimit-limit")
        reset = parse_reset(headers.get("x-ratelimit-reset"), wall)
        try:
            low = remaining is not None and (
                float(remaining) <= 0
                or (limit is not None and float(remaining) < float(limit) * self.remaining_fraction)
            )
        except ValueError:
            low = False
        if low and reset is not None:
            candidates.append(reset)
        if self.backoff_field and isinstance(body, dict | list):
            found = jmespath.search(self.backoff_field, body)
            if isinstance(found, int | float) and not isinstance(found, bool):
                candidates.append(float(found))
        if not candidates:
            return None
        wait = max(candidates)
        if wait <= self.max_wait:  # a longer wait is refused by the client (RateLimitedError), not held
            self.hold(wait)
        return wait
