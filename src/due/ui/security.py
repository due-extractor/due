"""Local-only access control for `due ui` (ADR-008).

* **Host check:** only `127.0.0.1:<port>`, `localhost:<port>` or `[::1]:<port>` (blocks DNS rebinding).
* **Session token:** a random token printed once in the terminal. Opening `/?token=…` swaps it for an
  HttpOnly, SameSite=Strict cookie and redirects to a clean URL; every other request needs the cookie.
* **Same origin:** state-changing requests must carry a matching `Origin` (or `Referer`) header.
* **Headers:** a strict Content-Security-Policy (scripts from this server only), no framing, no referrer.
"""

from __future__ import annotations

import secrets
from collections.abc import Awaitable, Callable, MutableMapping
from http import HTTPStatus
from http.cookies import SimpleCookie
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from due.spec.loader import builtin_defaults

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# Alpine.js evaluates its expressions with Function(), hence 'unsafe-eval'; nothing loads from elsewhere.
CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-eval'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'"
)


def _settings() -> dict[str, Any]:
    ui: dict[str, Any] = builtin_defaults()["internal"]["ui"]
    return ui


def new_token() -> str:
    return secrets.token_urlsafe(int(_settings()["token_bytes"]))


def is_loopback(host: str) -> bool:
    return host.strip("[]") in {str(h) for h in _settings()["loopback"]}


def allowed_hosts(port: int) -> set[str]:
    names = {str(h) for h in _settings()["loopback"]}
    return {f"[{h}]:{port}" if ":" in h else f"{h}:{port}" for h in names}


def _headers(scope: Scope) -> dict[str, str]:
    return {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}


class LocalOnly:
    """ASGI middleware enforcing the rules in the module docstring."""

    def __init__(self, app: ASGIApp, *, token: str, port: int) -> None:
        self.app, self.token, self.port = app, token, port
        self.hosts = allowed_hosts(port)
        self.origins = {f"http://{h}" for h in self.hosts}
        self.cookie = str(_settings()["cookie"])

    async def _reply(self, send: Send, status: int, body: str, extra: list[tuple[bytes, bytes]]) -> None:
        headers = [
            (b"content-type", b"text/plain; charset=utf-8"),
            (b"cache-control", b"no-store"),
            *extra,
        ]
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body.encode()})

    def _has_session(self, headers: dict[str, str]) -> bool:
        jar: SimpleCookie = SimpleCookie()
        try:
            jar.load(headers.get("cookie", ""))
        except Exception:  # malformed cookie header: treat as absent
            return False
        morsel = jar.get(self.cookie)
        return morsel is not None and secrets.compare_digest(morsel.value, self.token)

    def _same_origin(self, headers: dict[str, str]) -> bool:
        origin = headers.get("origin")
        if origin:
            return origin in self.origins
        referer = headers.get("referer")
        if referer:
            parts = urlsplit(referer)
            return f"{parts.scheme}://{parts.netloc}" in self.origins
        return False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = _headers(scope)
        if headers.get("host", "") not in self.hosts:
            await self._reply(
                send, HTTPStatus.MISDIRECTED_REQUEST, "due ui only answers on its loopback address", []
            )
            return
        query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        offered = (query.get("token") or [""])[0]
        if offered and secrets.compare_digest(offered, self.token):
            rest = {k: v for k, v in query.items() if k != "token"}
            target = scope.get("path", "/") + (f"?{urlencode(rest, doseq=True)}" if rest else "")
            cookie = f"{self.cookie}={self.token}; HttpOnly; SameSite=Strict; Path=/"
            await self._reply(
                send,
                HTTPStatus.SEE_OTHER,
                "signed in",
                [(b"location", target.encode()), (b"set-cookie", cookie.encode())],
            )
            return
        if not self._has_session(headers):
            await self._reply(
                send,
                HTTPStatus.UNAUTHORIZED,
                "open the address printed by `due ui` in the terminal (it carries the token)",
                [],
            )
            return
        if scope["method"] not in SAFE_METHODS and not self._same_origin(headers):
            await self._reply(send, HTTPStatus.FORBIDDEN, "cross-origin request refused", [])
            return

        async def secured(message: Message) -> None:
            if message["type"] == "http.response.start":
                current = list(message.get("headers", []))
                own_csp = any(k.lower() == b"content-security-policy" for k, _ in current)
                csp = [] if own_csp else [(b"content-security-policy", CSP.encode())]
                message["headers"] = [
                    *current,
                    *csp,
                    (b"x-frame-options", b"DENY"),
                    (b"x-content-type-options", b"nosniff"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"cache-control", b"no-store"),
                ]
            await send(message)

        await self.app(scope, receive, secured)
