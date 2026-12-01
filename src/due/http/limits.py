"""Safety limits (SPEC §2.5): stop cleanly before a runaway loop burns quota or money."""

from __future__ import annotations

from dataclasses import dataclass, field

from due.errors import LimitExceeded
from due.http.clock import Clock
from due.spec.models import Limits


@dataclass
class LimitTracker:
    """Counts requests/pages/records and wall time for one unit of work.

    Raises `LimitExceeded` the moment a limit would be crossed; the caller stops without committing.
    """

    limits: Limits
    clock: Clock = field(default_factory=Clock)
    requests: int = 0
    throttled: int = 0  # HTTP 429 answers (a cost signal, not a limit; ADR-012)
    pages: int = 0
    records: int = 0
    _started: float | None = None

    def __post_init__(self) -> None:
        self.start()  # the runtime budget starts when the unit of work starts

    def start(self) -> None:
        if self._started is None:
            self._started = self.clock.monotonic()

    def check_runtime(self) -> None:
        self.start()
        cap = self.limits.max_runtime
        if cap is not None and self._started is not None:
            elapsed = self.clock.monotonic() - self._started
            if elapsed > cap.total_seconds():
                raise LimitExceeded("max_runtime", f"{elapsed:.0f}s")

    def count_request(self) -> None:
        self.check_runtime()
        if self.limits.max_requests is not None and self.requests >= self.limits.max_requests:
            raise LimitExceeded("max_requests", self.limits.max_requests)
        self.requests += 1

    def count_throttled(self) -> None:
        self.throttled += 1

    def count_page(self) -> None:
        if self.limits.max_pages is not None and self.pages >= self.limits.max_pages:
            raise LimitExceeded("max_pages", self.limits.max_pages)
        self.pages += 1

    def count_records(self, n: int) -> None:
        if self.limits.max_records is not None and self.records + n > self.limits.max_records:
            raise LimitExceeded("max_records", self.limits.max_records)
        self.records += n
