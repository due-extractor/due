"""The DUE HTTP client (M2): one async client per source/host.

send loop per request:
  safety limits → circuit breaker → rate limiter → concurrency slot → auth → conditional headers
  → HTTP → adaptive rate signals → success | auth refresh (once) | retry with backoff | error
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import random
import ssl
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import certifi
import httpx

from due import __version__
from due.errors import (
    AuthError,
    CircuitOpenError,
    ClientHTTPError,
    HttpError,
    RateLimitedError,
    RequestSummary,
    TransientHTTPError,
)
from due.http.auth import Authenticator, build_authenticator
from due.http.circuit import CircuitBreaker
from due.http.clock import Clock
from due.http.limits import LimitTracker
from due.http.ratelimit import RateLimiter, default_burst, parse_retry_after, requested_wait
from due.http.request import Renderer, RequestParts
from due.http.retry import RetryPolicy, classify_exception
from due.http.shared_rate import open_shared
from due.secrets import SecretResolver
from due.spec import models as m
from due.spec.loader import builtin_defaults
from due.spec.templating import TemplateEngine
from due.units import parse_duration, parse_size

log = logging.getLogger("due.http")
EventCallback = Callable[[str, Mapping[str, Any]], None]


@dataclass
class Fetched:
    """A successful response plus delivery facts."""

    response: httpx.Response
    attempts: int
    not_modified: bool = False
    path: Path | None = None  # set when the body was streamed to a file (downloads)


@dataclass
class ConditionalCache:
    """ETag / Last-Modified validators per URL. In-memory here; persisted in lake state from M4."""

    validators: dict[str, tuple[str | None, str | None]] = field(default_factory=dict)

    def headers_for(self, url: str, mode: str) -> dict[str, str]:
        etag, modified = self.validators.get(url, (None, None))
        if mode == "etag" and etag:
            return {"If-None-Match": etag}
        if mode == "last_modified" and modified:
            return {"If-Modified-Since": modified}
        return {}

    def store(self, url: str, response: httpx.Response) -> None:
        etag, modified = response.headers.get("etag"), response.headers.get("last-modified")
        if etag or modified:
            self.validators[url] = (etag, modified)


def http2_available() -> bool:
    return importlib.util.find_spec("h2") is not None


def build_ssl(network: m.Network, resolver: SecretResolver, root: Path | None) -> ssl.SSLContext | bool:
    """System trust (certifi) + optional corporate CA bundle (additive) + optional mTLS cert."""
    if not network.verify:
        log.warning("TLS verification is DISABLED for this source (network.verify: false)")
        return False

    def path(p: str) -> str:
        candidate = Path(p)
        return str(candidate if candidate.is_absolute() or root is None else root / candidate)

    ctx = ssl.create_default_context(cafile=certifi.where())
    if network.ca_bundle:
        ctx.load_verify_locations(cafile=path(network.ca_bundle))
    if network.client_cert:
        cert = network.client_cert
        password = resolver.resolve(cert.password) if cert.password else None
        ctx.load_cert_chain(path(cert.cert), path(cert.key), password=password)
    return ctx


_UNIT_LIMITS: ContextVar[LimitTracker | None] = ContextVar("due_unit_limits", default=None)
"""The running unit's limits/counters. Per asyncio task, so units running in parallel on one shared
client (same source: one rate limiter and circuit) never see each other's counts (ADR-012 §3)."""


class HttpClient:
    """Resilient async HTTP client for one source."""

    def __init__(
        self,
        source: m.Source,
        *,
        resolver: SecretResolver,
        engine: TemplateEngine | None = None,
        vars: Mapping[str, Any] | None = None,
        limits: LimitTracker | None = None,
        clock: Clock | None = None,
        project_root: Path | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        conditional: ConditionalCache | None = None,
        on_event: EventCallback | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self.source = source
        self.resolver = resolver
        self.clock = clock or Clock()
        self.renderer = Renderer(engine or TemplateEngine(), resolver)
        self._limits = limits or LimitTracker(source.limits, self.clock)
        self.conditional = conditional or ConditionalCache()
        self.on_event = on_event or (lambda name, data: None)
        internal = builtin_defaults()["internal"]["http"]
        self._error_chars = int(internal["error_body_chars"])
        self._chunk_bytes = parse_size(builtin_defaults()["internal"]["extract"]["download_chunk_bytes"])
        self._retry_after_max = parse_duration(internal["retry_after_max"]).total_seconds()
        self.retry = RetryPolicy(source.retry, rng or random.Random())
        cb = source.retry.circuit_breaker
        self.circuit = CircuitBreaker(cb.failures, cb.cooldown.total_seconds(),
                                      int(internal["circuit_half_open_trials"]), self.clock)  # fmt: skip
        rl = source.rate_limit
        burst = default_burst(rl.requests_per_second, rl.burst, float(internal["default_burst_ratio"]))
        self.rate = RateLimiter(rl.requests_per_second, burst, rl.adaptive,
                                float(internal["ratelimit_remaining_fraction"]), self._retry_after_max,
                                rl.backoff_field, self.clock)  # fmt: skip
        if rl.scope == "machine":  # one limit per API host for every DUE process here (ADR-012 §4)
            self.rate.shared = open_shared(_host_key(source.base_url))
        self._slots = asyncio.Semaphore(rl.max_concurrency)
        self.auth: Authenticator = build_authenticator(
            source.auth, renderer=self.renderer, send_raw=self._send_unauthenticated, clock=self.clock,
            root=project_root, vars=vars or {}, internal=internal,
        )  # fmt: skip
        headers = {"User-Agent": str(internal["user_agent"]).format(version=__version__)}
        headers.update({k: self.renderer.text(v, {}) for k, v in source.headers.items()})
        net = source.network
        timeout = source.retry.timeout
        self._client = httpx.AsyncClient(
            base_url=self.renderer.text(source.base_url, {}),
            headers=headers,
            timeout=httpx.Timeout(timeout.read.total_seconds(), connect=timeout.connect.total_seconds()),
            limits=httpx.Limits(
                max_connections=rl.max_concurrency, max_keepalive_connections=rl.max_concurrency
            ),
            verify=build_ssl(net, resolver, project_root),
            # an injected transport (tests) must not be bypassed by a proxy mount
            proxy=self.renderer.text(net.proxy, {}) if net.proxy and transport is None else None,
            http2=net.http2 and http2_available(),
            transport=transport,
            trust_env=True,
            follow_redirects=True,
        )

    # ------------------------------------------------------------ lifecycle

    @property
    def limits(self) -> LimitTracker:
        """This task's unit limits if one was set (`client.limits = ...`), else the client's own."""
        return _UNIT_LIMITS.get() or self._limits

    @limits.setter
    def limits(self, value: LimitTracker) -> None:
        _UNIT_LIMITS.set(value)  # visible to this task and the tasks it starts (child fan-out)

    async def __aenter__(self) -> HttpClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()
        if self.rate.shared is not None:
            self.rate.shared.close()

    # ------------------------------------------------------------ building

    def build(self, parts: RequestParts) -> httpx.Request:
        return self._client.build_request(
            parts.method, parts.url, params=parts.params or None, headers=parts.headers or None,
            json=parts.json if parts.data is None and parts.content is None else None, data=parts.data,
            content=parts.content,
        )  # fmt: skip

    def summary(self, request: httpx.Request, status: int | None = None) -> RequestSummary:
        return RequestSummary(request.method, self.resolver.redact(str(request.url)), status)

    async def fetch(self, spec: m.Request, context: Mapping[str, Any] | None = None) -> Fetched:
        """Render a spec request with `context`, then send it."""
        parts = self.renderer.request(spec, context or {})
        return await self.send(self.build(parts), conditional=spec.conditional)

    async def _send_unauthenticated(self, parts: RequestParts) -> httpx.Response:
        return (await self.send(self.build(parts), authenticate=False, raise_for_status=False)).response

    # ------------------------------------------------------------ the send loop

    async def send(
        self,
        request: httpx.Request,
        *,
        conditional: str = "none",
        authenticate: bool = True,
        raise_for_status: bool = True,
        stream_to: Path | None = None,
    ) -> Fetched:
        failures = 0
        refreshed = False
        key = str(request.url)
        while True:
            if not self.circuit.allow():
                raise CircuitOpenError(
                    f"circuit open after repeated failures; retry in {self.circuit.retry_in():.0f}s",
                    self.summary(request), failures,
                )  # fmt: skip
            self.limits.count_request()
            await self.rate.acquire()
            async with self._slots:
                if authenticate:
                    await self.auth.apply(request)
                if conditional != "none":
                    request.headers.update(self.conditional.headers_for(key, conditional))
                try:
                    response = await self._client.send(request, stream=stream_to is not None)
                    if stream_to is not None and response.status_code < httpx.codes.BAD_REQUEST:
                        await self._stream_body(response, stream_to)
                    else:
                        await response.aread()
                except httpx.HTTPError as exc:
                    kind = classify_exception(exc)
                    if kind is None or not self.retry.retries_kind(kind):
                        raise TransientHTTPError(f"{type(exc).__name__}: {exc}", self.summary(request),
                                                 failures + 1) from exc  # fmt: skip
                    failures = await self._after_failure(request, failures, f"{kind} ({type(exc).__name__})")
                    continue
            status = response.status_code
            if status == httpx.codes.TOO_MANY_REQUESTS:
                self.limits.count_throttled()
            self.rate.observe(response.headers, _json_or_none(response) if self.rate.backoff_field else None)
            if status == httpx.codes.NOT_MODIFIED and conditional != "none":
                self.circuit.record_success()
                return Fetched(response, failures + 1, not_modified=True)
            if status < httpx.codes.BAD_REQUEST or (
                not raise_for_status and not self.retry.retries_status(status)
            ):
                self.circuit.record_success()
                if conditional != "none":
                    self.conditional.store(key, response)
                return Fetched(
                    response, failures + 1, path=stream_to if status < httpx.codes.BAD_REQUEST else None
                )
            if status in (httpx.codes.UNAUTHORIZED, httpx.codes.FORBIDDEN) and authenticate:
                if not refreshed and await self.auth.refresh(status):
                    refreshed = True
                    continue
                reason = "authentication failed" if status == httpx.codes.UNAUTHORIZED else "access forbidden"
                message = f"{reason} (HTTP {status}){self._snippet(response)}"
                raise AuthError(message, self.summary(request, status), failures + 1)
            if self.retry.retries_status(status):
                self._refuse_long_wait(request, response, failures)
                wait = None if self.rate.adaptive else parse_retry_after(response.headers.get("retry-after"),
                                                                         self.clock.wall())  # fmt: skip
                count = status != httpx.codes.TOO_MANY_REQUESTS  # throttling is not a host failure
                failures = await self._after_failure(request, failures, f"HTTP {status}", wait, count,
                                                     self._snippet(response))  # fmt: skip
                continue
            error = ClientHTTPError if status < httpx.codes.INTERNAL_SERVER_ERROR else HttpError
            raise error(
                f"HTTP {status}{self._snippet(response)}", self.summary(request, status), failures + 1
            )

    async def _stream_body(self, response: httpx.Response, target: Path) -> None:
        """Write a (possibly huge) body to `target` in chunks; memory stays flat (ADR-003)."""
        try:
            with target.open("wb") as fh:
                async for chunk in response.aiter_bytes(self._chunk_bytes):
                    fh.write(chunk)
        finally:
            await response.aclose()

    async def _after_failure(
        self,
        request: httpx.Request,
        failures: int,
        reason: str,
        server_wait: float | None = None,
        count_for_circuit: bool = True,
        detail: str = "",
    ) -> int:
        failures += 1
        if count_for_circuit and self.circuit.record_failure():
            self.on_event("circuit.opened", {"host": request.url.host, "reason": reason})
            log.warning("circuit opened for %s after %s", request.url.host, reason)
        if failures >= self.retry.max_attempts:
            raise TransientHTTPError(f"gave up after {failures} attempt(s): {reason}{detail}",
                                     self.summary(request), failures)  # fmt: skip
        delay = self.retry.delay(failures)
        if server_wait is not None:
            delay = max(delay, min(server_wait, self._retry_after_max))
        log.info("retry %d/%d in %.1fs: %s [%s]", failures, self.retry.max_attempts - 1, delay, reason,
                 self.summary(request))  # fmt: skip
        await self.clock.sleep(delay)
        return failures

    def _refuse_long_wait(self, request: httpx.Request, response: httpx.Response, failures: int) -> None:
        """Fail now when the server asks for a longer wait than DUE will ever sleep."""
        asked = requested_wait(response.headers, self.clock.wall())
        if asked is None or asked <= self._retry_after_max:
            return
        retry_at = datetime.fromtimestamp(self.clock.wall() + asked, UTC).strftime("%Y-%m-%d %H:%M UTC")
        raise RateLimitedError(
            f"rate limited (HTTP {response.status_code}): the server asks to wait {_wait_text(asked)}, "
            f"longer than DUE waits ({_wait_text(self._retry_after_max)}); run again after {retry_at}"
            f"{self._snippet(response)}",
            self.summary(request, response.status_code),
            failures + 1,
            wait=asked,
        )

    def _snippet(self, response: httpx.Response) -> str:
        text = response.text[: self._error_chars].strip()
        return f": {self.resolver.redact(text)}" if text else ""


def _host_key(base_url: str) -> str:
    """What the shared rate limit is keyed by: scheme://host[:port] of the source's base URL."""
    parts = urlsplit(base_url)
    return f"{parts.scheme}://{parts.netloc}".lower() if parts.netloc else base_url.lower()


def _wait_text(seconds: float) -> str:
    """20719 -> '5h 45m'; under an hour -> '15m'; under a minute -> '30s'."""
    td = timedelta(seconds=round(seconds))
    hours, rest = divmod(td, timedelta(hours=1))
    minutes = rest // timedelta(minutes=1)
    if hours:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    return f"{minutes}m" if minutes else f"{td.seconds}s"


def _json_or_none(response: httpx.Response) -> Any:
    if "json" not in response.headers.get("content-type", ""):
        return None
    try:
        return response.json()
    except ValueError:
        return None
