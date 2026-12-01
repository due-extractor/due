"""M2 HTTP core: auth, retries, rate limits, circuit breaker, limits, conditional requests, TLS."""

from __future__ import annotations

import asyncio
import random
import textwrap
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from due.errors import (
    AuthError,
    CircuitOpenError,
    ClientHTTPError,
    HookError,
    HttpError,
    LimitExceeded,
    RateLimitedError,
    TransientHTTPError,
)
from due.hooks import load_hook
from due.http import ConditionalCache, FakeClock, HttpClient, LimitTracker
from due.http.circuit import CircuitBreaker, State
from due.http.client import build_ssl, http2_available
from due.http.ratelimit import RateLimiter, default_burst, parse_reset, parse_retry_after, requested_wait
from due.http.request import Renderer
from due.http.retry import RetryPolicy, classify_exception
from due.secrets import SecretResolver
from due.spec import models as m
from due.spec.loader import load_source
from due.spec.templating import TemplateEngine

Handler = Callable[[httpx.Request], httpx.Response]


def make_source(
    tmp_path: Path, source_block: str = "", stream_block: str = "request: { path: /items }"
) -> tuple[m.Source, m.Stream]:
    text = (
        "spec_version: 1\nsource:\n  name: demo\n  base_url: https://api.test\n"
        + textwrap.indent(textwrap.dedent(source_block), "  ")
        + "streams:\n  items:\n"
        + textwrap.indent(textwrap.dedent(stream_block), "    ")
    )
    f = tmp_path / "demo.yaml"
    f.write_text(text, encoding="utf-8")
    src, issues = load_source(f, root=tmp_path)
    assert src is not None, [i.render() for i in issues]
    return src.spec, src.streams["items"].spec


FAST_RETRY = "retry: { max_attempts: 3, backoff: { initial: 1s, max: 8s, multiplier: 2, jitter: none } }\n"


def client(
    source: m.Source,
    handler: Handler,
    *,
    env: dict[str, str] | None = None,
    clock: FakeClock | None = None,
    root: Path | None = None,
    events: list[tuple[str, Any]] | None = None,
) -> HttpClient:
    sink = events if events is not None else []
    return HttpClient(
        source,
        resolver=SecretResolver(env=env or {}),
        clock=clock or FakeClock(),
        transport=httpx.MockTransport(handler),
        project_root=root,
        on_event=lambda name, data: sink.append((name, data)),
        rng=random.Random(7),
    )


def run(coro: Any) -> Any:
    return asyncio.run(coro)


# ---------------------------------------------------------------- auth


@pytest.mark.parametrize(
    ("auth", "check"),
    [
        ("auth: { type: bearer, token: '${T}' }", lambda r: r.headers["authorization"] == "Bearer s3cr3t"),
        ("auth: { type: basic, username: u, password: '${T}' }",
         lambda r: r.headers["authorization"] == "Basic dTpzM2NyM3Q="),
        ("auth: { type: api_key, value: '${T}' }", lambda r: r.headers["x-api-key"] == "s3cr3t"),
        ("auth: { type: api_key, in: query, name: key, value: '${T}' }",
         lambda r: r.url.params["key"] == "s3cr3t"),
        ("auth: { type: none }", lambda r: "authorization" not in r.headers),
    ],
)  # fmt: skip
def test_static_auth(tmp_path: Path, auth: str, check: Callable[[httpx.Request], bool]) -> None:
    source, stream = make_source(tmp_path, auth + "\n")
    seen: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        return httpx.Response(200, json=[])

    async def go() -> None:
        async with client(source, handler, env={"T": "s3cr3t"}) as c:
            await c.fetch(stream.request)  # type: ignore[arg-type]

    run(go())
    assert check(seen[0])


def test_query_secret_is_redacted_in_errors(tmp_path: Path) -> None:
    source, stream = make_source(tmp_path, "auth: { type: api_key, in: query, name: key, value: '${T}' }\n")

    async def go() -> None:
        async with client(
            source, lambda r: httpx.Response(404, text="no key s3cr3t here"), env={"T": "s3cr3t"}
        ) as c:
            await c.fetch(stream.request)  # type: ignore[arg-type]

    with pytest.raises(ClientHTTPError) as exc:
        run(go())
    assert "s3cr3t" not in str(exc.value) and "***" in str(exc.value)
    assert exc.value.request is not None and exc.value.request.status == 404


def test_oauth2_fetch_cache_expiry_and_refresh(tmp_path: Path) -> None:
    source, stream = make_source(
        tmp_path,
        "auth: { type: oauth2_client_credentials, token_url: https://auth.test/token, client_id: app,"
        " client_secret: '${CS}', scopes: [read, write] }\n",
    )
    tokens = iter(["tok1", "tok2", "tok3"])
    forms: list[bytes] = []
    unauthorized_once = {"done": False}

    def handler(r: httpx.Request) -> httpx.Response:
        if r.url.host == "auth.test":
            forms.append(r.content)
            return httpx.Response(200, json={"access_token": next(tokens), "expires_in": 120})
        if r.headers["authorization"] == "Bearer tok2" and not unauthorized_once["done"]:
            unauthorized_once["done"] = True
            return httpx.Response(401)
        return httpx.Response(200, json={"auth": r.headers["authorization"]})

    clock = FakeClock()

    async def go() -> list[str]:
        out = []
        async with client(source, handler, env={"CS": "csecret"}, clock=clock) as c:
            out.append((await c.fetch(stream.request)).response.json()["auth"])  # type: ignore[arg-type]
            out.append((await c.fetch(stream.request)).response.json()["auth"])  # cached
            clock.advance(100)  # 120s - 30s skew → expired
            out.append((await c.fetch(stream.request)).response.json()["auth"])  # tok2 → 401 → tok3
        return out

    assert run(go()) == ["Bearer tok1", "Bearer tok1", "Bearer tok3"]
    assert b"grant_type=client_credentials" in forms[0] and b"scope=read+write" in forms[0]


def test_oauth2_bad_token_response(tmp_path: Path) -> None:
    source, stream = make_source(
        tmp_path,
        "auth: { type: oauth2_client_credentials, token_url: https://auth.test/t, client_id: a,"
        " client_secret: '${S}' }\n",
    )
    for handler, msg in [
        (lambda r: httpx.Response(400, json={"error": "invalid_client"}), "token request failed"),
        (lambda r: httpx.Response(200, json={"nope": 1}), "no access_token"),
    ]:

        async def go(h: Handler = handler) -> None:
            async with client(source, h, env={"S": "x"}) as c:
                await c.fetch(stream.request)  # type: ignore[arg-type]

        with pytest.raises(AuthError, match=msg):
            run(go())


CHAIN = """\
auth:
  type: chain
  steps:
    login:
      request: { method: POST, path: /login, json: { user: u, password: "${PW}" } }
      extract: { token: data.token }
  apply: { header: Authorization, value: "Bearer {{ steps.login.token }}" }
  ttl: 10m
"""


def test_chain_login_extract_ttl_and_refresh(tmp_path: Path) -> None:
    source, stream = make_source(tmp_path, CHAIN)
    logins: list[Any] = []
    counter = {"n": 0}

    def handler(r: httpx.Request) -> httpx.Response:
        if r.url.path == "/login":
            logins.append(r.content)
            counter["n"] += 1
            return httpx.Response(200, json={"data": {"token": f"t{counter['n']}"}})
        if r.headers["authorization"] == "Bearer t2" and counter["n"] == 2 and len(logins) == 2:
            return (
                httpx.Response(401)
                if not getattr(handler, "rejected", False) and _mark(handler)
                else httpx.Response(200, json=r.headers["authorization"])
            )
        return httpx.Response(200, json=r.headers["authorization"])

    clock = FakeClock()

    async def go() -> list[str]:
        async with client(source, handler, env={"PW": "pw1"}, clock=clock) as c:
            a = (await c.fetch(stream.request)).response.json()  # type: ignore[arg-type]
            b = (await c.fetch(stream.request)).response.json()  # type: ignore[arg-type]
            clock.advance(601)  # ttl expired → login again (t2) → 401 → refresh → login (t3)
            d = (await c.fetch(stream.request)).response.json()  # type: ignore[arg-type]
            return [a, b, d]

    assert run(go()) == ["Bearer t1", "Bearer t1", "Bearer t3"]
    assert b'"password":"pw1"' in logins[0].replace(b" ", b"")


def _mark(handler: Any) -> bool:
    handler.rejected = True
    return True


def test_chain_step_failure(tmp_path: Path) -> None:
    source, stream = make_source(tmp_path, CHAIN)

    async def go() -> None:
        async with client(source, lambda r: httpx.Response(403), env={"PW": "x"}) as c:
            await c.fetch(stream.request)  # type: ignore[arg-type]

    with pytest.raises(AuthError, match="auth chain step 'login' failed"):
        run(go())


def test_hook_auth_sync_and_async(tmp_path: Path) -> None:
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "sign.py").write_text(
        "def sync_sign(request, ctx):\n"
        "    request.headers['X-Sig'] = ctx.secret('KEY') + ':' + str(ctx.vars.get('org'))\n"
        "    return request\n"
        "async def async_sign(request, ctx):\n"
        "    request.headers['X-Async'] = '1'\n"
        "def broken(request, ctx):\n"
        "    raise RuntimeError('boom')\n"
        "def wrong(request, ctx):\n"
        "    return 42\n",
        encoding="utf-8",
    )
    seen: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        return httpx.Response(200)

    for func, expect in [("sync_sign", ("x-sig", "k1:acme")), ("async_sign", ("x-async", "1"))]:
        source, stream = make_source(tmp_path, f"auth: {{ type: hook, hook: 'hooks.sign:{func}' }}\n")

        async def go(s: m.Source = source, st: m.Stream = stream) -> None:
            c = HttpClient(
                s,
                resolver=SecretResolver(env={"KEY": "k1"}),
                vars={"org": "acme"},
                transport=httpx.MockTransport(handler),
                project_root=tmp_path,
                clock=FakeClock(),
            )
            async with c:
                await c.fetch(st.request)  # type: ignore[arg-type]

        run(go())
        assert seen[-1].headers[expect[0]] == expect[1]
    for func, msg in [("broken", "failed: boom"), ("wrong", "must return the request")]:
        source, stream = make_source(tmp_path, f"auth: {{ type: hook, hook: 'hooks.sign:{func}' }}\n")

        async def bad(s: m.Source = source, st: m.Stream = stream) -> None:
            async with client(s, handler, root=tmp_path) as c:
                await c.fetch(st.request)  # type: ignore[arg-type]

        with pytest.raises(HookError, match=msg):
            run(bad())


def test_load_hook_errors(tmp_path: Path) -> None:
    (tmp_path / "hooks").mkdir()
    (tmp_path / "hooks" / "bad.py").write_text("raise ValueError('at import')\n", encoding="utf-8")
    (tmp_path / "hooks" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    for ref, msg in [
        ("nocolon", "invalid hook reference"),
        ("hooks.missing:f", "not found"),
        ("hooks.bad:f", "error while importing"),
        ("hooks.ok:nope", "no callable 'nope'"),
    ]:
        with pytest.raises(HookError, match=msg):
            load_hook(ref, tmp_path)
    with pytest.raises(HookError, match="needs a project folder"):
        load_hook("hooks.ok:x", None)


def test_unauthorized_without_refresh_is_auth_error(tmp_path: Path) -> None:
    source, stream = make_source(tmp_path, "auth: { type: bearer, token: '${T}' }\n")

    async def go() -> None:
        async with client(source, lambda r: httpx.Response(401), env={"T": "x"}) as c:
            await c.fetch(stream.request)  # type: ignore[arg-type]

    with pytest.raises(AuthError, match="authentication failed"):
        run(go())


# ---------------------------------------------------------------- retries & errors


def test_retry_then_success_with_exponential_backoff(tmp_path: Path) -> None:
    source, stream = make_source(tmp_path, FAST_RETRY)
    statuses = iter([503, 502, 200])
    clock = FakeClock()

    async def go() -> int:
        async with client(source, lambda r: httpx.Response(next(statuses)), clock=clock) as c:
            return (await c.fetch(stream.request)).attempts  # type: ignore[arg-type]

    assert run(go()) == 3
    assert clock.slept == [1.0, 2.0]  # jitter: none → 1s, 2s


def test_retries_exhausted(tmp_path: Path) -> None:
    source, stream = make_source(tmp_path, FAST_RETRY)

    async def go() -> None:
        async with client(source, lambda r: httpx.Response(503, text="overloaded")) as c:
            await c.fetch(stream.request)  # type: ignore[arg-type]

    with pytest.raises(TransientHTTPError, match="gave up after 3 attempt") as exc:
        run(go())
    assert exc.value.attempts == 3 and "overloaded" in str(exc.value)


@pytest.mark.parametrize(
    ("status", "error"), [(404, ClientHTTPError), (400, ClientHTTPError), (501, HttpError)]
)
def test_non_retryable_status(tmp_path: Path, status: int, error: type[Exception]) -> None:
    source, stream = make_source(tmp_path, FAST_RETRY)
    calls: list[int] = []

    def handler(r: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(status)

    async def go() -> None:
        async with client(source, handler) as c:
            await c.fetch(stream.request)  # type: ignore[arg-type]

    with pytest.raises(error):
        run(go())
    assert len(calls) == 1


def test_timeout_and_connect_errors_are_retried(tmp_path: Path) -> None:
    source, stream = make_source(tmp_path, FAST_RETRY)
    errors: list[Exception] = [httpx.ReadTimeout("slow"), httpx.ConnectError("refused")]

    def handler(r: httpx.Request) -> httpx.Response:
        if errors:
            raise errors.pop(0)
        return httpx.Response(200)

    async def go() -> int:
        async with client(source, handler) as c:
            return (await c.fetch(stream.request)).attempts  # type: ignore[arg-type]

    assert run(go()) == 3


def test_transport_error_not_in_retry_on(tmp_path: Path) -> None:
    source, stream = make_source(tmp_path, "retry: { retry_on: [503] }\n")

    def handler(r: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    async def go() -> None:
        async with client(source, handler) as c:
            await c.fetch(stream.request)  # type: ignore[arg-type]

    with pytest.raises(TransientHTTPError, match="ConnectError"):
        run(go())


def test_retry_after_honoured_when_not_adaptive(tmp_path: Path) -> None:
    source, stream = make_source(tmp_path, FAST_RETRY + "rate_limit: { adaptive: false }\n")
    responses = iter([httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(200)])
    clock = FakeClock()

    async def go() -> None:
        async with client(source, lambda r: next(responses), clock=clock) as c:
            await c.fetch(stream.request)  # type: ignore[arg-type]

    run(go())
    assert clock.slept == [7.0]


def test_retry_after_via_adaptive_hold_is_not_doubled(tmp_path: Path) -> None:
    source, stream = make_source(tmp_path, FAST_RETRY)
    responses = iter([httpx.Response(429, headers={"Retry-After": "5"}), httpx.Response(200)])
    clock = FakeClock()

    async def go() -> None:
        async with client(source, lambda r: next(responses), clock=clock) as c:
            await c.fetch(stream.request)  # type: ignore[arg-type]

    run(go())
    assert sum(clock.slept) == pytest.approx(5.0)  # backoff 1s + remaining hold 4s


@pytest.mark.parametrize("adaptive", [True, False], ids=["adaptive", "plain"])
def test_long_retry_after_fails_fast_instead_of_waiting(tmp_path: Path, adaptive: bool) -> None:
    """NASA's DEMO_KEY answers 429 with Retry-After of hours: waiting 15m and retrying cannot work."""
    mode = "true" if adaptive else "false"
    source, stream = make_source(tmp_path, FAST_RETRY + "rate_limit: { adaptive: " + mode + " }\n")
    calls: list[str] = []
    clock = FakeClock()

    def handler(r: httpx.Request) -> httpx.Response:
        calls.append(str(r.url))
        return httpx.Response(429, headers={"Retry-After": "20719"}, text="OVER_RATE_LIMIT")

    async def go() -> None:
        async with client(source, handler, clock=clock) as c:
            await c.fetch(stream.request)  # type: ignore[arg-type]

    with pytest.raises(
        RateLimitedError, match=r"wait 5h 45m, longer than DUE waits \(15m\); run again after"
    ) as err:
        run(go())
    assert len(calls) == 1 and sum(clock.slept) == 0  # one request, no sleeping
    assert err.value.wait == 20719 and "OVER_RATE_LIMIT" in str(err.value)


def test_exhausted_quota_reset_far_away_fails_fast(tmp_path: Path) -> None:
    source, stream = make_source(tmp_path, FAST_RETRY)
    clock = FakeClock()
    reset = str(int(clock.wall() + 2 * 3600))
    headers = {"x-ratelimit-remaining": "0", "x-ratelimit-limit": "60", "x-ratelimit-reset": reset}

    async def go() -> None:
        async with client(source, lambda r: httpx.Response(429, headers=headers), clock=clock) as c:
            await c.fetch(stream.request)  # type: ignore[arg-type]

    with pytest.raises(RateLimitedError, match="wait 2h,"):
        run(go())


def test_requested_wait_reads_retry_after_then_exhausted_reset() -> None:
    now = 1_000_000_000.0
    assert requested_wait({"retry-after": "90"}, now) == 90
    assert requested_wait({"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(now) + 50)}, now) == 50
    assert (
        requested_wait({"x-ratelimit-remaining": "3", "x-ratelimit-reset": str(int(now) + 50)}, now) is None
    )
    assert requested_wait({"x-ratelimit-remaining": "lots"}, now) is None
    assert requested_wait({}, now) is None


def test_retry_policy_jitter_modes() -> None:
    def policy(jitter: str) -> RetryPolicy:
        spec = m.Retry.model_validate({
            "max_attempts": 5, "retry_on": [503], "stream_attempts": 1, "on_poison_page": "fail",
            "backoff": {"initial": "1s", "max": "5s", "multiplier": 2, "jitter": jitter},
            "circuit_breaker": {"failures": 3, "cooldown": "1m"}, "timeout": {"connect": "1s", "read": "1s"},
        })  # fmt: skip
        return RetryPolicy(spec, random.Random(1))

    assert [policy("none").delay(n) for n in (1, 2, 3, 4)] == [1.0, 2.0, 4.0, 5.0]
    assert all(0 <= policy("full").delay(3) <= 4 for _ in range(5))
    assert 2 <= policy("equal").delay(3) <= 4
    assert classify_exception(httpx.ConnectTimeout("x")) == "timeout"
    assert classify_exception(httpx.RemoteProtocolError("x")) == "connect"
    assert classify_exception(ValueError()) is None


# ---------------------------------------------------------------- rate limiting


def test_token_bucket_spacing() -> None:
    clock = FakeClock()
    limiter = RateLimiter(rate=2, burst=1, adaptive=False, remaining_fraction=0.05, max_wait=60, clock=clock)

    async def go() -> None:
        for _ in range(4):
            await limiter.acquire()

    run(go())
    assert clock.slept == pytest.approx([0.5, 0.5, 0.5])


def test_unlimited_rate_never_waits() -> None:
    clock = FakeClock()
    limiter = RateLimiter(
        rate=None, burst=None, adaptive=True, remaining_fraction=0.05, max_wait=60, clock=clock
    )

    async def go() -> None:
        await asyncio.gather(*(limiter.acquire() for _ in range(10)))

    run(go())
    assert clock.slept == []


def test_adaptive_signals() -> None:
    clock = FakeClock()
    limiter = RateLimiter(rate=None, burst=None, adaptive=True, remaining_fraction=0.05, max_wait=60,
                          backoff_field="backoff", clock=clock)  # fmt: skip
    reset = str(int(clock.wall() + 30))
    assert (
        limiter.observe(
            {"x-ratelimit-remaining": "2", "x-ratelimit-limit": "100", "x-ratelimit-reset": reset}
        )
        == 30
    )
    assert limiter.observe({"x-ratelimit-remaining": "50", "x-ratelimit-limit": "100"}) is None
    assert limiter.observe({}, {"backoff": 10, "items": []}) == 10
    before = limiter._hold_until
    assert limiter.observe({"retry-after": "9999"}) == 9999  # reported as asked ...
    assert limiter._hold_until == before  # ... but not held: the client fails fast instead
    off = RateLimiter(
        rate=None, burst=None, adaptive=False, remaining_fraction=0.05, max_wait=60, clock=clock
    )
    assert off.observe({"retry-after": "5"}) is None


def test_header_parsers() -> None:
    now = 1_000.0
    assert parse_retry_after("12", now) == 12
    later = datetime.fromtimestamp(now + 20, tz=UTC)
    assert parse_retry_after(format_datetime(later, usegmt=True), now) == pytest.approx(20, abs=1)
    assert parse_retry_after("garbage", now) is None and parse_retry_after(None, now) is None
    assert parse_reset("30", now) == 30  # delta form
    assert parse_reset(str(1_700_000_000), 1_699_999_990) == 10  # epoch form
    assert parse_reset("x", now) is None


def test_concurrency_slots(tmp_path: Path) -> None:
    source, stream = make_source(tmp_path, "rate_limit: { max_concurrency: 2 }\n")
    state = {"now": 0, "peak": 0}

    async def handler(r: httpx.Request) -> httpx.Response:
        state["now"] += 1
        state["peak"] = max(state["peak"], state["now"])
        await asyncio.sleep(0.01)
        state["now"] -= 1
        return httpx.Response(200)

    async def go() -> None:
        c = HttpClient(source, resolver=SecretResolver(env={}), transport=httpx.MockTransport(handler))
        async with c:
            await asyncio.gather(*(c.fetch(stream.request) for _ in range(8)))  # type: ignore[arg-type]

    run(go())
    assert state["peak"] == 2


# ---------------------------------------------------------------- circuit breaker


def test_circuit_breaker_state_machine() -> None:
    clock = FakeClock()
    cb = CircuitBreaker(failures=2, cooldown=10, half_open_trials=1, clock=clock)
    assert cb.allow() and not cb.record_failure()
    assert cb.record_failure() and cb.state is State.OPEN
    assert not cb.allow() and cb.retry_in() == 10
    clock.advance(10)
    assert cb.allow() and cb.state is State.HALF_OPEN
    assert not cb.allow()  # only one trial
    assert cb.record_failure() and cb.state is State.OPEN  # trial failed → open again
    clock.advance(10)
    assert cb.allow()
    cb.record_success()
    assert cb.state is State.CLOSED and cb.times_opened == 2


def test_client_circuit_opens_and_fails_fast(tmp_path: Path) -> None:
    source, stream = make_source(
        tmp_path,
        "retry: { max_attempts: 2, circuit_breaker: { failures: 2, cooldown: 1m },"
        " backoff: { initial: 1s, jitter: none } }\n",
    )
    events: list[tuple[str, Any]] = []
    calls: list[int] = []

    def handler(r: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(503)

    async def go() -> None:
        async with client(source, handler, events=events) as c:
            with pytest.raises(TransientHTTPError):
                await c.fetch(stream.request)  # type: ignore[arg-type]
            with pytest.raises(CircuitOpenError, match="circuit open"):
                await c.fetch(stream.request)  # type: ignore[arg-type]

    run(go())
    assert len(calls) == 2 and events[0][0] == "circuit.opened"


# ---------------------------------------------------------------- safety limits


def test_max_requests_limit(tmp_path: Path) -> None:
    source, stream = make_source(tmp_path, "limits: { max_requests: 2 }\n")

    async def go() -> None:
        async with client(source, lambda r: httpx.Response(200)) as c:
            for _ in range(3):
                await c.fetch(stream.request)  # type: ignore[arg-type]

    with pytest.raises(LimitExceeded, match="max_requests = 2"):
        run(go())


def test_limit_tracker_pages_records_runtime() -> None:
    clock = FakeClock()
    limits = m.Limits(max_requests=None, max_pages=1, max_records=10, max_runtime=timedelta(seconds=5))
    t = LimitTracker(limits, clock)
    t.count_page()
    with pytest.raises(LimitExceeded, match="max_pages"):
        t.count_page()
    t.count_records(10)
    with pytest.raises(LimitExceeded, match="max_records"):
        t.count_records(1)
    clock.advance(6)
    with pytest.raises(LimitExceeded, match="max_runtime"):
        t.count_request()


# ---------------------------------------------------------------- conditional requests


def test_etag_conditional_requests(tmp_path: Path) -> None:
    source, stream = make_source(tmp_path, stream_block="request: { path: /items, conditional: etag }")
    seen: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        if r.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(200, json=[1], headers={"ETag": '"v1"'})

    async def go() -> list[bool]:
        async with client(source, handler) as c:
            first = await c.fetch(stream.request)  # type: ignore[arg-type]
            second = await c.fetch(stream.request)  # type: ignore[arg-type]
            return [first.not_modified, second.not_modified]

    assert run(go()) == [False, True]
    assert "if-none-match" not in seen[0].headers


def test_conditional_cache_last_modified() -> None:
    cache = ConditionalCache()
    cache.store("u", httpx.Response(200, headers={"Last-Modified": "Wed, 21 Oct 2015 07:28:00 GMT"}))
    assert cache.headers_for("u", "last_modified") == {"If-Modified-Since": "Wed, 21 Oct 2015 07:28:00 GMT"}
    assert cache.headers_for("u", "etag") == {} and cache.headers_for("other", "etag") == {}


# ---------------------------------------------------------------- request rendering & network


def test_renderer_secrets_never_pass_through_templates() -> None:
    renderer = Renderer(TemplateEngine(), SecretResolver(env={"TOKEN": "{{ 7 * 7 }}"}))
    # the secret value looks like a template but must be inserted verbatim
    assert renderer.text("t=${TOKEN} n={{ 6 * 7 }}", {}) == "t={{ 7 * 7 }} n=42"
    # data from the context cannot introduce a ${…} reference
    assert renderer.text("{{ parent.x }}", {"parent": {"x": "${TOKEN}"}}) == "${TOKEN}"


def test_renderer_request_parts() -> None:
    renderer = Renderer(TemplateEngine(), SecretResolver(env={"K": "v"}))
    spec = m.Request.model_validate({
        "method": "POST", "path": "/r/{{ partition.id }}", "url": None, "params": {"a": "${K}", "skip": None},
        "headers": {"X": "{{ partition.id }}"}, "json": {"q": ["{{ partition.id }}"]}, "conditional": "none",
    })  # fmt: skip
    parts = renderer.request(spec, {"partition": {"id": 9}})
    assert (parts.url, parts.params, parts.headers, parts.json) == (
        "/r/9",
        {"a": "v"},
        {"X": "9"},
        {"q": ["9"]},
    )


def test_build_ssl_and_network_options(tmp_path: Path) -> None:
    resolver = SecretResolver(env={})
    off = m.Network(proxy=None, ca_bundle=None, client_cert=None, verify=False, http2=False)
    assert build_ssl(off, resolver, None) is False
    on = off.model_copy(update={"verify": True})
    assert build_ssl(on, resolver, None) is not False
    missing = on.model_copy(update={"ca_bundle": "nope.pem"})
    with pytest.raises(FileNotFoundError):
        build_ssl(missing, resolver, tmp_path)
    assert isinstance(http2_available(), bool)


def test_client_with_proxy_and_http2_flag(tmp_path: Path) -> None:
    source, stream = make_source(tmp_path, "network: { proxy: 'http://proxy.test:3128', http2: true }\n")

    async def go() -> int:
        async with client(source, lambda r: httpx.Response(200)) as c:
            return (await c.fetch(stream.request)).response.status_code  # type: ignore[arg-type]

    assert run(go()) == 200


def test_default_burst_leaves_the_api_a_margin() -> None:
    assert default_burst(20, None, 0.5) == 10  # unset: half the rate, so the API's bucket never runs dry
    assert default_burst(20, 20, 0.5) == 20  # set: kept as given
    assert default_burst(0.5, None, 0.5) == 1  # slow APIs: at least one request
    assert default_burst(None, None, 0.5) is None  # unlimited stays unlimited


def test_client_uses_half_the_rate_as_burst_unless_set(tmp_path: Path) -> None:
    unset, _ = make_source(tmp_path, "rate_limit: { requests_per_second: 20 }\n")
    given, _ = make_source(tmp_path, "rate_limit: { requests_per_second: 20, burst: 20 }\n")
    ok = lambda r: httpx.Response(200)  # noqa: E731
    assert client(unset, ok).rate.capacity == 10.0
    assert client(given, ok).rate.capacity == 20.0
