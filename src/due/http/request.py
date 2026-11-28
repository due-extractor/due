"""Turn a spec `Request` into concrete request parts: expressions rendered, secrets injected.

Security: secrets never pass through the template engine, and data from API responses cannot
introduce new `${…}` references. Each reference in the *spec text* is swapped for an opaque token
before rendering and replaced with its value afterwards (ADR-001).
"""

from __future__ import annotations

import secrets as _secrets
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from due.secrets import SecretResolver
from due.secrets.refs import REF_RE, parse_ref
from due.spec.models import Request
from due.spec.templating import TemplateEngine


@dataclass(frozen=True)
class RequestParts:
    method: str
    url: str  # relative to the client's base_url, or absolute
    params: dict[str, Any]
    headers: dict[str, str]
    json: Any
    data: Mapping[str, str] | None = None  # form-encoded body (e.g. OAuth2 token requests)
    content: str | bytes | None = None  # raw body (e.g. a SOAP envelope)


class Renderer:
    """Renders strings (and nested structures) from the spec with a runtime context."""

    def __init__(self, engine: TemplateEngine, resolver: SecretResolver) -> None:
        self.engine = engine
        self.resolver = resolver

    def text(self, raw: str, context: Mapping[str, Any]) -> str:
        tokens: dict[str, str] = {}

        def protect(match: Any) -> str:
            token = f"__due_secret_{_secrets.token_hex()}__"
            tokens[token] = match.group(1)
            return token

        protected = REF_RE.sub(protect, raw)
        rendered = self.engine.render(protected, context) if self.engine.is_template(protected) else protected
        for token, body in tokens.items():
            rendered = rendered.replace(token, self.resolver.resolve_ref(parse_ref(body)))
        return rendered

    def value(self, raw: Any, context: Mapping[str, Any]) -> Any:
        if isinstance(raw, str):
            return self.text(raw, context)
        if isinstance(raw, Mapping):
            return {str(k): self.value(v, context) for k, v in raw.items()}
        if isinstance(raw, list):
            return [self.value(v, context) for v in raw]
        return raw

    def request(self, spec: Request, context: Mapping[str, Any]) -> RequestParts:
        url = self.text(spec.url, context) if spec.url else self.text(spec.path, context)
        params = {k: v for k, v in self.value(spec.params, context).items() if v is not None}
        return RequestParts(
            method=spec.method,
            url=url,
            params=params,
            headers={k: str(v) for k, v in self.value(spec.headers, context).items()},
            json=self.value(spec.json_body, context),
        )
