"""Retry policy (SPEC §2.3): which failures retry, and how long to wait between attempts."""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Literal

import httpx

from due.spec.models import Retry

FailureKind = Literal["timeout", "connect"]


def classify_exception(exc: BaseException) -> FailureKind | None:
    """Map transport exceptions to the `retry_on` kinds; None = not a transport failure."""
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.TransportError):  # connect, read, write, protocol errors
        return "connect"
    return None


@dataclass
class RetryPolicy:
    spec: Retry
    rng: random.Random = field(default_factory=random.Random)

    @property
    def max_attempts(self) -> int:
        return self.spec.max_attempts

    def retries_status(self, status: int) -> bool:
        return status in self.spec.retry_on

    def retries_kind(self, kind: FailureKind) -> bool:
        return kind in self.spec.retry_on

    def delay(self, retry_number: int) -> float:
        """Wait before retry #`retry_number` (1 = first retry): exponential, capped, jittered."""
        b = self.spec.backoff
        base = min(b.max.total_seconds(), b.initial.total_seconds() * b.multiplier ** (retry_number - 1))
        if b.jitter == "full":
            return self.rng.uniform(0, base)
        if b.jitter == "equal":
            half = base / 2  # due: allow-literal — "equal jitter" is defined as half fixed, half random
            return half + self.rng.uniform(0, half)
        return base
