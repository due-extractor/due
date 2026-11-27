"""Live chaos tests against a real httpbin (plan §7). Run with: pytest -m live

Override the target with DUE_HTTPBIN_URL (e.g. a self-hosted `kennethreitz/httpbin` container).
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from due.errors import AuthError, TransientHTTPError
from due.http import HttpClient
from due.secrets import SecretResolver
from tests.unit.test_http import make_source

pytestmark = pytest.mark.live
BASE = os.environ.get("DUE_HTTPBIN_URL", "https://httpbin.org")
QUICK = "retry: { max_attempts: 3, backoff: { initial: 200ms, max: 1s, multiplier: 2, jitter: none },"
QUICK += " timeout: { connect: 10s, read: 10s } }\n"


def live_source(tmp_path: Path, block: str = "", stream: str = "request: { path: /get }") -> Any:
    # a block with its own retry settings replaces the quick defaults (duplicate keys are rejected)
    settings = block if block.startswith("retry:") else QUICK + block
    src, st = make_source(tmp_path, settings, stream)
    return src.model_copy(update={"base_url": BASE}), st


async def fetch(source: Any, stream: Any, env: dict[str, str] | None = None) -> httpx.Response:
    async with HttpClient(source, resolver=SecretResolver(env=env or {})) as c:
        return (await c.fetch(stream.request)).response


def test_live_503_is_retried_then_gives_up(tmp_path: Path) -> None:
    source, stream = live_source(tmp_path, stream="request: { path: /status/503 }")
    started = time.monotonic()
    with pytest.raises(TransientHTTPError) as exc:
        asyncio.run(fetch(source, stream))
    assert exc.value.attempts == 3
    assert time.monotonic() - started >= 0.6  # 200ms + 400ms backoff really happened


def test_live_read_timeout_is_retried(tmp_path: Path) -> None:
    block = "retry: { max_attempts: 2, backoff: { initial: 100ms, jitter: none }, timeout: { read: 1s } }\n"
    source, stream = live_source(tmp_path, block, "request: { path: /delay/5 }")
    with pytest.raises(TransientHTTPError, match="timeout") as exc:
        asyncio.run(fetch(source, stream))
    assert exc.value.attempts == 2


def test_live_bearer_and_basic_auth(tmp_path: Path) -> None:
    source, stream = live_source(
        tmp_path, "auth: { type: bearer, token: '${TOK}' }\n", "request: { path: /bearer }"
    )
    assert asyncio.run(fetch(source, stream, {"TOK": "abc"})).json()["token"] == "abc"
    source, stream = live_source(
        tmp_path,
        "auth: { type: basic, username: u, password: '${PW}' }\n",
        "request: { path: /basic-auth/u/p4ss }",
    )
    assert asyncio.run(fetch(source, stream, {"PW": "p4ss"})).json()["authenticated"] is True
    with pytest.raises(AuthError):
        asyncio.run(fetch(source, stream, {"PW": "wrong"}))


def test_live_api_key_header_query_and_user_agent(tmp_path: Path) -> None:
    source, stream = live_source(
        tmp_path, "auth: { type: api_key, name: X-Key, value: '${K}' }\n", "request: { path: /headers }"
    )
    headers = asyncio.run(fetch(source, stream, {"K": "k1"})).json()["headers"]
    assert headers["X-Key"] == "k1" and headers["User-Agent"].startswith("due/")
    source, stream = live_source(tmp_path, "auth: { type: api_key, in: query, name: key, value: '${K}' }\n")
    assert asyncio.run(fetch(source, stream, {"K": "k2"})).json()["args"] == {"key": "k2"}


def test_live_etag_304(tmp_path: Path) -> None:
    source, stream = live_source(tmp_path, stream="request: { path: /etag/v1, conditional: etag }")

    async def go() -> list[bool]:
        async with HttpClient(source, resolver=SecretResolver(env={})) as c:
            first = await c.fetch(stream.request)
            second = await c.fetch(stream.request)
            return [first.not_modified, second.not_modified]

    assert asyncio.run(go()) == [False, True]


def test_live_adaptive_rate_limit_headers(tmp_path: Path) -> None:
    reset = int(time.time()) + 4  # leaves >= 3s after the first real request
    path = f"/response-headers?X-RateLimit-Remaining=0&X-RateLimit-Limit=10&X-RateLimit-Reset={reset}"
    source, stream = live_source(tmp_path, stream=f"request: {{ path: '{path}' }}")

    async def go() -> float:
        async with HttpClient(source, resolver=SecretResolver(env={})) as c:
            await c.fetch(stream.request)
            started = time.monotonic()
            await c.fetch(stream.request)  # must wait for the advertised reset
            return time.monotonic() - started

    assert asyncio.run(go()) >= 1.5
