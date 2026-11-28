"""Authentication plugins (SPEC §2.1).

Each plugin mutates an outgoing `httpx.Request` (`apply`) and may refresh its credentials once
when the server answers 401/403 (`refresh`). Plugins that need their own HTTP calls (OAuth2, login
chains) use `send_raw`, the client's retrying sender without authentication.
"""

from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol

import httpx
import jmespath

from due.errors import AuthError, HookError, RequestSummary
from due.hooks import call_hook, load_hook
from due.http.clock import Clock
from due.http.request import Renderer, RequestParts
from due.spec import models as m

SendRaw = Callable[[RequestParts], Awaitable[httpx.Response]]


class Authenticator(Protocol):
    async def apply(self, request: httpx.Request) -> None: ...

    async def refresh(self, status: int) -> bool: ...


@dataclass(frozen=True)
class HookContext:
    """Read-only view handed to user hooks."""

    vars: Mapping[str, Any]
    secret: Callable[[str], str]


class NoAuthenticator:
    async def apply(self, request: httpx.Request) -> None:
        return None

    async def refresh(self, status: int) -> bool:
        return False


@dataclass
class ApiKeyAuthenticator:
    spec: m.ApiKeyAuth
    renderer: Renderer

    async def apply(self, request: httpx.Request) -> None:
        value = self.renderer.text(self.spec.value, {})
        if not value:  # optional credential left empty (e.g. ${KEY:-}): send none
            return
        if self.spec.in_ == "header":
            request.headers[self.spec.name] = value
        else:
            request.url = request.url.copy_merge_params({self.spec.name: value})

    async def refresh(self, status: int) -> bool:
        return False


@dataclass
class BearerAuthenticator:
    spec: m.BearerAuth
    renderer: Renderer

    async def apply(self, request: httpx.Request) -> None:
        token = self.renderer.text(self.spec.token, {})
        if token:  # optional credential left empty (e.g. ${TOKEN:-}): send none
            request.headers["Authorization"] = f"Bearer {token}"

    async def refresh(self, status: int) -> bool:
        return False


@dataclass
class BasicAuthenticator:
    spec: m.BasicAuth
    renderer: Renderer

    async def apply(self, request: httpx.Request) -> None:
        user = self.renderer.text(self.spec.username, {})
        password = self.renderer.text(self.spec.password, {})
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        request.headers["Authorization"] = f"Basic {token}"

    async def refresh(self, status: int) -> bool:
        return False


@dataclass
class OAuth2ClientCredentialsAuthenticator:
    """Client-credentials grant; caches the token until shortly before it expires."""

    spec: m.OAuth2ClientCredentials
    renderer: Renderer
    send_raw: SendRaw
    clock: Clock
    expiry_skew: float
    default_ttl: float
    _token: str | None = None
    _expires_at: float = 0.0
    fetches: int = 0

    async def _fetch(self) -> None:
        form = {
            "grant_type": "client_credentials",
            "client_id": self.renderer.text(self.spec.client_id, {}),
            "client_secret": self.renderer.text(self.spec.client_secret, {}),
        }
        if self.spec.scopes:
            form["scope"] = " ".join(self.spec.scopes)
        if self.spec.audience:
            form["audience"] = self.spec.audience
        parts = RequestParts("POST", self.spec.token_url, {}, {"Accept": "application/json"}, None)
        response = await self.send_raw(_with_form(parts, form))
        summary = RequestSummary("POST", self.spec.token_url, response.status_code)
        if response.status_code >= httpx.codes.BAD_REQUEST:
            raise AuthError("OAuth2 token request failed", summary)
        try:
            payload = response.json()
            self._token = str(payload["access_token"])
        except (ValueError, KeyError, TypeError) as exc:
            raise AuthError("OAuth2 token response has no access_token", summary) from exc
        ttl = float(payload.get("expires_in") or self.default_ttl)
        self._expires_at = self.clock.wall() + max(ttl - self.expiry_skew, 0.0)
        self.fetches += 1
        self.renderer.resolver.remember(self._token)

    async def apply(self, request: httpx.Request) -> None:
        if self._token is None or self.clock.wall() >= self._expires_at:
            await self._fetch()
        request.headers["Authorization"] = f"Bearer {self._token}"

    async def refresh(self, status: int) -> bool:
        if status != httpx.codes.UNAUTHORIZED:
            return False
        self._token = None
        return True


@dataclass
class ChainAuthenticator:
    """Request chaining: run the steps (e.g. login), then apply a header built from their output."""

    spec: m.ChainAuth
    renderer: Renderer
    send_raw: SendRaw
    clock: Clock
    vars: Mapping[str, Any] = field(default_factory=dict)
    _header_value: str | None = None
    _obtained_at: float = 0.0
    runs: int = 0

    async def _run(self) -> None:
        steps: dict[str, Any] = {}
        for name, step in self.spec.steps.items():
            context = {"steps": steps, "var": self.vars}
            response = await self.send_raw(self.renderer.request(step.request, context))
            summary = RequestSummary(step.request.method, step.request.url or step.request.path,
                                     response.status_code)  # fmt: skip
            if response.status_code >= httpx.codes.BAD_REQUEST:
                raise AuthError(f"auth chain step '{name}' failed", summary)
            try:
                body: Any = response.json()
            except ValueError:
                body = {"text": response.text}
            output = dict(body) if isinstance(body, dict) else {"body": body}
            for key, path in (step.extract or {}).items():
                output[key] = jmespath.search(path, body)
            steps[name] = output
        value = self.renderer.text(self.spec.apply.value, {"steps": steps, "var": self.vars})
        self._header_value = value
        self._obtained_at = self.clock.wall()
        self.runs += 1
        self.renderer.resolver.remember(value)

    def _expired(self) -> bool:
        ttl = self.spec.ttl
        return ttl is not None and self.clock.wall() - self._obtained_at >= ttl.total_seconds()

    async def apply(self, request: httpx.Request) -> None:
        if self._header_value is None or self._expired():
            await self._run()
        request.headers[self.spec.apply.header] = self._header_value or ""

    async def refresh(self, status: int) -> bool:
        if status not in self.spec.refresh_on:
            return False
        self._header_value = None
        return True


@dataclass
class HookAuthenticator:
    spec: m.HookAuth
    root: Path | None
    context: HookContext

    async def apply(self, request: httpx.Request) -> None:
        func = load_hook(self.spec.hook, self.root)
        result = await call_hook(func, request, self.context)
        if result is not None and not isinstance(result, httpx.Request):
            raise HookError(f"auth hook {self.spec.hook} must return the request (or None)")
        if isinstance(result, httpx.Request) and result is not request:
            request.headers.update(result.headers)
            request.url = result.url

    async def refresh(self, status: int) -> bool:
        return False


def _with_form(parts: RequestParts, form: Mapping[str, str]) -> RequestParts:
    return replace(parts, data=dict(form))


def build_authenticator(
    spec: m.Auth,
    *,
    renderer: Renderer,
    send_raw: SendRaw,
    clock: Clock,
    root: Path | None,
    vars: Mapping[str, Any],
    internal: Mapping[str, Any],
) -> Authenticator:
    from due.units import parse_duration

    if isinstance(spec, m.ApiKeyAuth):
        return ApiKeyAuthenticator(spec, renderer)
    if isinstance(spec, m.BearerAuth):
        return BearerAuthenticator(spec, renderer)
    if isinstance(spec, m.BasicAuth):
        return BasicAuthenticator(spec, renderer)
    if isinstance(spec, m.OAuth2ClientCredentials):
        return OAuth2ClientCredentialsAuthenticator(
            spec, renderer, send_raw, clock,
            expiry_skew=parse_duration(internal["oauth2_expiry_skew"]).total_seconds(),
            default_ttl=parse_duration(internal["oauth2_default_ttl"]).total_seconds(),
        )  # fmt: skip
    if isinstance(spec, m.ChainAuth):
        return ChainAuthenticator(spec, renderer, send_raw, clock, vars)
    if isinstance(spec, m.HookAuth):
        ctx = HookContext(vars=vars, secret=lambda name: renderer.resolver.resolve(f"${{{name}}}"))
        return HookAuthenticator(spec, root, ctx)
    return NoAuthenticator()
