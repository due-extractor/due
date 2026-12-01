"""M9 stage 4 (ADR-012 §4): one rate limit per API host shared by every DUE process on the machine."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from due.http import FakeClock
from due.http.client import _host_key
from due.http.ratelimit import RateLimiter
from due.http.shared_rate import SharedSlots, open_shared, state_dir


def test_two_processes_interleave_their_slots(tmp_path: Path) -> None:
    db = tmp_path / "slots.sqlite"
    a, b = SharedSlots("https://api.test", db), SharedSlots("https://api.test", db)  # two processes
    now = 1000.0
    waits = [x.reserve(now, rate=10, burst=1) for x in (a, b, a, b)]
    assert waits == pytest.approx([0.0, 0.1, 0.2, 0.3])  # one schedule, 10 per second, across both
    a.close()
    b.close()


def test_burst_then_steady_rate(tmp_path: Path) -> None:
    slots = SharedSlots("https://api.test", tmp_path / "s.sqlite")
    waits = [slots.reserve(500.0, rate=4, burst=3) for _ in range(5)]
    assert waits == pytest.approx([0.0, 0.0, 0.0, 0.25, 0.5])
    later = slots.reserve(510.0, rate=4, burst=3)  # quiet for a while: the burst is available again
    assert later == 0.0
    slots.close()


def test_hosts_are_independent(tmp_path: Path) -> None:
    db = tmp_path / "s.sqlite"
    a, b = SharedSlots("https://a.test", db), SharedSlots("https://b.test", db)
    assert a.reserve(1.0, rate=1, burst=1) == 0.0
    assert b.reserve(1.0, rate=1, burst=1) == 0.0  # a different API: its own limit
    a.close()
    b.close()


def test_a_server_hold_delays_every_process(tmp_path: Path) -> None:
    db = tmp_path / "s.sqlite"
    a, b = SharedSlots("https://api.test", db), SharedSlots("https://api.test", db)
    a.hold_until(103.0)  # process A got Retry-After: 3 at t=100
    assert b.reserve(100.0, rate=None, burst=1) == pytest.approx(3.0)  # B waits too, even unlimited
    assert b.reserve(104.0, rate=None, burst=1) == 0.0
    a.close()
    b.close()


def test_limiters_in_two_clients_share_one_schedule(tmp_path: Path) -> None:
    clock = FakeClock()
    db = tmp_path / "s.sqlite"

    def limiter() -> RateLimiter:
        r = RateLimiter(rate=5, burst=1, adaptive=True, remaining_fraction=0.05, max_wait=60, clock=clock)
        r.shared = SharedSlots("https://api.test", db)
        return r

    one, two = limiter(), limiter()

    async def go() -> None:
        for _ in range(3):
            await one.acquire()
            await two.acquire()

    asyncio.run(go())
    assert clock.now - 1_700_000_000.0 == pytest.approx(1.0)  # 6 requests at 5/s: 1 s, not 0.4 s each
    one.hold(2.0)  # a 429 seen by one client...
    before = clock.now
    asyncio.run(two.acquire())  # ...makes the other wait too
    assert clock.now - before >= 2.0


def test_state_dir_and_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DUE_STATE_DIR", str(tmp_path / "state"))
    assert state_dir() == tmp_path / "state"
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    monkeypatch.setenv("DUE_STATE_DIR", str(blocker))  # can't create a directory here
    assert open_shared("https://api.test") is None  # falls back to per-process limiting, never fails


def test_host_key() -> None:
    assert _host_key("HTTPS://API.Example.com/v1/") == "https://api.example.com"
    assert _host_key("http://127.0.0.1:8090/crm") == "http://127.0.0.1:8090"
