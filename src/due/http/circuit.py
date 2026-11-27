"""Per-host circuit breaker (SPEC §2.3 `retry.circuit_breaker`)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from due.http.clock import Clock


class State(Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass
class CircuitBreaker:
    """Opens after `failures` consecutive transient failures; fails fast for `cooldown` seconds,
    then lets `half_open_trials` requests through. A success closes it, a failure re-opens it.
    """

    failures: int
    cooldown: float
    half_open_trials: int
    clock: Clock = field(default_factory=Clock)
    state: State = State.CLOSED
    consecutive: int = 0
    opened_at: float = 0.0
    trials_left: int = 0
    times_opened: int = 0

    def allow(self) -> bool:
        if self.state is State.OPEN:
            if self.clock.monotonic() - self.opened_at < self.cooldown:
                return False
            self.state = State.HALF_OPEN
            self.trials_left = self.half_open_trials
        if self.state is State.HALF_OPEN:
            if self.trials_left <= 0:
                return False
            self.trials_left -= 1
        return True

    def retry_in(self) -> float:
        return max(0.0, self.cooldown - (self.clock.monotonic() - self.opened_at))

    def record_success(self) -> None:
        self.state = State.CLOSED
        self.consecutive = 0

    def record_failure(self) -> bool:
        """Returns True when this failure opened (or re-opened) the circuit."""
        self.consecutive += 1
        if self.state is State.HALF_OPEN or self.consecutive >= self.failures:
            opened = self.state is not State.OPEN
            self.state = State.OPEN
            self.opened_at = self.clock.monotonic()
            self.times_opened += int(opened)
            return opened
        return False
