"""Injectable time sources so retry/rate-limit logic is testable without real sleeping."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

Sleep = Callable[[float], Awaitable[None]]


@dataclass
class Clock:
    """`monotonic()` for intervals, `wall()` for HTTP dates/epoch resets, `sleep()` to wait."""

    monotonic: Callable[[], float] = time.monotonic
    wall: Callable[[], float] = time.time
    sleep: Sleep = asyncio.sleep


@dataclass
class FakeClock(Clock):
    """Deterministic clock for tests: sleeping advances time instantly and is recorded."""

    now: float = 1_700_000_000.0  # due: allow-literal — realistic epoch (2023) so resets parse as epochs
    slept: list[float] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.monotonic = lambda: self.now
        self.wall = lambda: self.now
        self.sleep = self._sleep

    async def _sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += max(seconds, 0.0)

    def advance(self, seconds: float) -> None:
        self.now += seconds
