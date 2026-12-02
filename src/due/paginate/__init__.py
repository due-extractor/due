"""Paginators (SPEC §3.2). Each computes the next request from the last response, or stops.

Every paginator runs behind a loop guard: a repeated request (same URL, params and body) raises
`PaginationLoop` instead of looping forever (legacy defect D2). `time_window` is handled by the
source (it slices the window and runs its `inner` paginator per slice).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol

import httpx
import jmespath

from due.errors import DecodeError, PaginationLoop
from due.hooks import load_hook
from due.http.request import RequestParts
from due.spec import models as m


@dataclass(frozen=True)
class PageInfo:
    """What a paginator sees about the page it just received."""

    response: httpx.Response
    body: Any  # decoded JSON body, or None for non-JSON payloads
    n_records: int
    number: int  # 1-based page number within this unit of work


class Paginator(Protocol):
    def first(self, parts: RequestParts) -> RequestParts: ...

    def next(self, parts: RequestParts, page: PageInfo) -> RequestParts | None: ...


def _search(path: str | None, body: Any) -> Any:
    if not path or body is None:
        return None
    try:
        return jmespath.search(path, body)
    except jmespath.exceptions.JMESPathError as exc:
        raise DecodeError(f"invalid pagination path {path!r}: {exc}") from exc


def _with_params(parts: RequestParts, extra: Mapping[str, Any]) -> RequestParts:
    return replace(parts, params={**parts.params, **extra})


class NoPagination:
    def first(self, parts: RequestParts) -> RequestParts:
        return parts

    def next(self, parts: RequestParts, page: PageInfo) -> RequestParts | None:
        return None

    def skip(self, parts: RequestParts) -> RequestParts | None:
        return None  # one request: skipping it ends the sequence


@dataclass
class PageNumber:
    spec: m.PageNumberPaginator
    page: int = 0

    def first(self, parts: RequestParts) -> RequestParts:
        self.page = self.spec.start
        return _with_params(parts, self._params())

    def _params(self) -> dict[str, Any]:
        out: dict[str, Any] = {self.spec.param: self.page}
        if self.spec.size_param and self.spec.size:
            out[self.spec.size_param] = self.spec.size
        return out

    def next(self, parts: RequestParts, page: PageInfo) -> RequestParts | None:
        if page.n_records == 0 or (self.spec.size and page.n_records < self.spec.size):
            return None
        total = _search(self.spec.total_pages_path, page.body)
        if isinstance(total, int | float) and page.number >= total:
            return None
        self.page += 1
        return _with_params(parts, self._params())

    def restore(self, parts: RequestParts) -> None:
        """Resume (G6): the page counter lives in the request."""
        self.page = int(parts.params.get(self.spec.param, self.spec.start))

    def skip(self, parts: RequestParts) -> RequestParts | None:
        """The request after a poisoned page (`on_poison_page: skip`): the next page number."""
        self.page += 1
        return _with_params(parts, self._params())


@dataclass
class OffsetLimit:
    spec: m.OffsetLimitPaginator
    offset: int = 0

    def first(self, parts: RequestParts) -> RequestParts:
        self.offset = self.spec.start
        return _with_params(
            parts, {self.spec.offset_param: self.offset, self.spec.limit_param: self.spec.limit}
        )

    def next(self, parts: RequestParts, page: PageInfo) -> RequestParts | None:
        if page.n_records == 0 or page.n_records < self.spec.limit:
            return None
        self.offset += self.spec.limit
        total = _search(self.spec.total_path, page.body)
        if isinstance(total, int | float) and self.offset - self.spec.start >= total:
            return None
        return _with_params(parts, {self.spec.offset_param: self.offset})

    def restore(self, parts: RequestParts) -> None:
        self.offset = int(parts.params.get(self.spec.offset_param, self.spec.start))

    def skip(self, parts: RequestParts) -> RequestParts | None:
        """The request after a poisoned page (`on_poison_page: skip`): the next offset."""
        self.offset += self.spec.limit
        return _with_params(parts, {self.spec.offset_param: self.offset})


@dataclass
class Cursor:
    spec: m.CursorPaginator

    def first(self, parts: RequestParts) -> RequestParts:
        return parts

    def next(self, parts: RequestParts, page: PageInfo) -> RequestParts | None:
        cursor = _search(self.spec.cursor_path, page.body)
        if self.spec.has_more_path is not None and not _search(self.spec.has_more_path, page.body):
            return None
        if cursor in (None, "", [], {}):
            return None
        if self.spec.in_ == "query":
            return _with_params(parts, {self.spec.param: cursor})
        body = dict(parts.json) if isinstance(parts.json, Mapping) else {}
        if self.spec.in_ == "body":
            body[self.spec.param] = cursor
        else:  # GraphQL variables
            variables = dict(body.get("variables") or {})
            variables[self.spec.variable or self.spec.param] = cursor
            body["variables"] = variables
        return replace(parts, json=body)


@dataclass
class NextUrl:
    spec: m.NextUrlPaginator

    def first(self, parts: RequestParts) -> RequestParts:
        return parts

    def next(self, parts: RequestParts, page: PageInfo) -> RequestParts | None:
        url = _search(self.spec.next_path, page.body)
        if not url or not isinstance(url, str):
            return None
        return replace(parts, url=url, params={})  # the next URL carries its own query string


@dataclass
class LinkHeader:
    spec: m.LinkHeaderPaginator

    def first(self, parts: RequestParts) -> RequestParts:
        return parts

    def next(self, parts: RequestParts, page: PageInfo) -> RequestParts | None:
        link = page.response.links.get(self.spec.rel)
        url = link.get("url") if link else None
        return replace(parts, url=url, params={}) if url else None


@dataclass
class HookPagination:
    spec: m.HookPaginator
    root: Path | None
    context: Mapping[str, Any] = field(default_factory=dict)

    def first(self, parts: RequestParts) -> RequestParts:
        return parts

    def next(self, parts: RequestParts, page: PageInfo) -> RequestParts | None:
        result = load_hook(self.spec.hook, self.root)(parts, page, self.context)
        if result is None or isinstance(result, RequestParts):
            return result
        if isinstance(result, Mapping):
            return replace(
                parts, **{k: v for k, v in result.items() if k in RequestParts.__dataclass_fields__}
            )
        raise DecodeError(f"pagination hook {self.spec.hook} must return RequestParts, a dict or None")


@dataclass
class LoopGuard:
    """Wraps a paginator; refuses to request the same page twice."""

    inner: Paginator
    seen: set[str] = field(default_factory=set)

    @staticmethod
    def fingerprint(parts: RequestParts) -> str:
        return json.dumps([parts.method, parts.url, parts.params, parts.json], sort_keys=True, default=str)

    def _check(self, parts: RequestParts) -> RequestParts:
        key = self.fingerprint(parts)
        if key in self.seen:
            raise PaginationLoop(
                f"the API returned a page/cursor/URL already requested ({parts.method} {parts.url}); "
                "stopping instead of looping forever"
            )
        self.seen.add(key)
        return parts

    def first(self, parts: RequestParts) -> RequestParts:
        return self._check(self.inner.first(parts))

    def next(self, parts: RequestParts, page: PageInfo) -> RequestParts | None:
        nxt = self.inner.next(parts, page)
        return self._check(nxt) if nxt is not None else None

    def skip(self, parts: RequestParts) -> RequestParts | None:
        """The request after a poisoned page. Only paginators whose next request doesn't come from
        the page body can do this (`skippable`); `due validate` rejects `skip` for the others."""
        skip = getattr(self.inner, "skip", None)
        if not callable(skip):
            raise DecodeError(
                "this pagination type takes its next page from the page itself; it can't skip one"
            )
        nxt = skip(parts)
        return self._check(nxt) if nxt is not None else None

    def restore(self, parts: RequestParts) -> RequestParts:
        """Resume from a checkpointed request (paginators that keep counters rebuild them)."""
        restore = getattr(self.inner, "restore", None)
        if callable(restore):
            restore(parts)
        return self._check(parts)


def build_paginator(
    spec: m.Paginator, *, root: Path | None = None, context: Mapping[str, Any] | None = None
) -> LoopGuard:
    """The paginator for a spec (time_window callers pass its `inner` spec, or get none)."""
    inner: Paginator
    if isinstance(spec, m.PageNumberPaginator):
        inner = PageNumber(spec)
    elif isinstance(spec, m.OffsetLimitPaginator):
        inner = OffsetLimit(spec)
    elif isinstance(spec, m.CursorPaginator):
        inner = Cursor(spec)
    elif isinstance(spec, m.NextUrlPaginator):
        inner = NextUrl(spec)
    elif isinstance(spec, m.LinkHeaderPaginator):
        inner = LinkHeader(spec)
    elif isinstance(spec, m.HookPaginator):
        inner = HookPagination(spec, root, context or {})
    elif isinstance(spec, m.TimeWindowPaginator):
        return (
            build_paginator(spec.inner, root=root, context=context)
            if spec.inner
            else LoopGuard(NoPagination())
        )
    else:
        inner = NoPagination()
    return LoopGuard(inner)
