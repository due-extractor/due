"""Sources (SPEC §3.1): turn a stream spec into pages of records.

Stream types: rest, graphql, soap, file, report (create → poll → download), and child streams
(a parent's records drive the requests). Matrix partitions and incremental windows feed the
request context; records are yielded exactly as the API returned them (EL, no transforms).
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from collections.abc import AsyncGenerator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import httpx
import jmespath

from due.decode import DecodeInput, decode_records
from due.decode.select import normalize, select_json
from due.errors import DecodeError, SourceError
from due.hooks import load_hook
from due.http.client import Fetched, HttpClient
from due.http.request import RequestParts
from due.paginate import PageInfo, build_paginator
from due.resources import check_parse
from due.sources.window import Window, incremental_params, slices
from due.spec import models as m
from due.spec.loader import builtin_defaults
from due.units import parse_size

__all__ = ["Page", "Poisoned", "StreamExtractor", "Window"]


@dataclass(frozen=True)
class Page:
    number: int
    url: str
    status: int
    records: list[dict[str, Any]]
    not_modified: bool = False
    next_parts: RequestParts | None = None  # the following request (resume checkpoints)
    reported_total: int | None = None
    """The API's own total, on the last page of a pagination sequence (integrity.reconcile_total)."""
    total_kind: str = "records"
    """What `reported_total` counts: records, or pages (from a paginator's total_pages_path)."""
    headers: Mapping[str, str] | None = None
    """Response headers (rate-limit headroom for `due doctor`)."""
    poisoned: Poisoned | None = None
    """Set when this page kept failing to decode and was skipped (`retry.on_poison_page: skip`)."""


@dataclass(frozen=True)
class Poisoned:
    """A page that kept failing to decode (LLD §6): kept in `_rejected/` instead of its records."""

    url: str
    status: int
    reason: str
    attempts: int
    raw: str
    """The response body as text (a download keeps its first `download_chunk_bytes`)."""


def _json_body(response: httpx.Response) -> Any:
    ctype = response.headers.get("content-type", "")
    if "json" not in ctype:
        text = response.text.lstrip()[:1]
        if text not in ("{", "["):
            return None
    check_parse(len(response.content))  # refuse a body that would not fit the budget (ADR-012 §2)
    try:
        return response.json()
    except ValueError:
        return None


class StreamExtractor:
    """Extracts one stream through a source's HttpClient."""

    def __init__(
        self,
        name: str,
        stream: m.Stream,
        client: HttpClient,
        *,
        vars: Mapping[str, Any] | None = None,
        root: Path | None = None,
        workdir: Path | None = None,
    ) -> None:
        self.name = name
        self.stream = stream
        self.client = client
        self.vars = dict(vars or {})
        self.root = root
        self.workdir = workdir
        extract = builtin_defaults()["internal"]["extract"]
        self._page_attempts = int(extract["page_decode_attempts"])
        self._raw_bytes = parse_size(extract["download_chunk_bytes"])

    # ------------------------------------------------------------ public

    async def pages(
        self,
        *,
        partition: Mapping[str, Any] | None = None,
        window: Window | None = None,
        parent: Mapping[str, Any] | None = None,
        state: Mapping[str, Any] | None = None,
        resume: tuple[RequestParts, int] | None = None,
    ) -> AsyncGenerator[Page, None]:
        """All pages for one (partition, window[, parent]); `resume` continues a checkpointed attempt."""
        size = (
            self.stream.paginate.window_size
            if isinstance(self.stream.paginate, m.TimeWindowPaginator)
            else None
        )
        for part in slices(window, size) if window is not None else [None]:
            ctx = self._context(partition or {}, part, parent, state or {})
            if self.stream.type == "report":
                async for page in self._report(ctx, part):
                    yield page
            else:
                async for page in self._paginate(ctx, part, resume):
                    yield page

    async def pages_for_parents(
        self, parents: Sequence[Mapping[str, Any]], **kwargs: Any
    ) -> AsyncGenerator[Page, None]:
        """Child streams: run the stream once per parent record, `parent.max_concurrency` at a time."""
        limit = self.stream.parent.max_concurrency if self.stream.parent else 1
        for start in range(0, len(parents), limit):
            batch = parents[start : start + limit]

            async def collect(rec: Mapping[str, Any]) -> list[Page]:
                return [p async for p in self.pages(parent=rec, **kwargs)]

            for result in await asyncio.gather(*(collect(rec) for rec in batch)):
                for page in result:
                    yield page

    # ------------------------------------------------------------ requests

    def _context(
        self, partition: Mapping[str, Any], window: Window | None, parent: Mapping[str, Any] | None,
        state: Mapping[str, Any],
    ) -> dict[str, Any]:  # fmt: skip
        return {
            "partition": dict(partition),
            "window": window.as_context() if window else {"start": None, "end": None, "id": None},
            "parent": dict(parent or {}),
            "state": dict(state),
            "var": self.vars,
            "steps": {},
        }

    def _base(self, ctx: Mapping[str, Any], window: Window | None) -> RequestParts:
        r = self.client.renderer
        s = self.stream
        if s.type == "graphql" and s.graphql:
            body = {"query": s.graphql.query, "variables": r.value(s.graphql.variables, ctx)}
            parts = RequestParts(
                "POST", r.text(s.graphql.endpoint, ctx), {}, {"Accept": "application/json"}, body
            )
        elif s.type == "soap" and s.soap:
            if s.soap.version == "1.1":
                headers = {"Content-Type": "text/xml; charset=utf-8", "SOAPAction": s.soap.action}
            else:
                headers = {"Content-Type": f'application/soap+xml; charset=utf-8; action="{s.soap.action}"'}
            parts = RequestParts("POST", r.text(s.soap.endpoint, ctx), {}, headers, None,
                                 content=r.text(s.soap.envelope, ctx).encode("utf-8"))  # fmt: skip
        else:
            assert s.request is not None  # guaranteed by Stream validation
            parts = r.request(s.request, ctx)
        extra = incremental_params(s, window)
        return replace(parts, params={**parts.params, **extra}) if extra else parts

    # ------------------------------------------------------------ paging

    async def _paginate(
        self, ctx: dict[str, Any], window: Window | None, resume: tuple[RequestParts, int] | None = None
    ) -> AsyncGenerator[Page, None]:
        paginator = build_paginator(self.stream.paginate, root=self.root, context=ctx)
        conditional = self.stream.request.conditional if self.stream.request else "none"
        parts: RequestParts | None
        if resume is not None:  # G6: continue from a checkpointed request
            parts, number = paginator.restore(resume[0]), resume[1]
        else:
            parts, number = paginator.first(self._base(ctx, window)), 0
        while parts is not None:
            number += 1
            self.client.limits.count_page()
            download = self.stream.type == "file"
            poisoned: Poisoned | None = None
            for tried in range(1, self._page_attempts + 1):  # page layer (LLD §6): fetch it again
                fetched = await self._send(parts, conditional, download)
                if fetched.not_modified:
                    yield Page(number, str(fetched.response.url), fetched.response.status_code, [], True)
                    return
                raw = self._raw(fetched)
                try:
                    body, records = self._decode(fetched, ctx)
                    break
                except DecodeError as exc:
                    if tried < self._page_attempts:
                        await self.client.clock.sleep(self.client.retry.delay(tried))
                        continue
                    url = self.client.resolver.redact(str(fetched.response.url))
                    reason = f"page {number} failed to decode {tried} times: {exc}"
                    if self.client.source.retry.on_poison_page == "fail":
                        raise DecodeError(f"{reason} ({url})") from exc
                    poisoned = Poisoned(
                        url, fetched.response.status_code, reason, tried, self.client.resolver.redact(raw)
                    )
                    body, records = None, []
            self.client.limits.count_records(len(records))
            if poisoned is not None:
                nxt = paginator.skip(parts)
                total, kind = None, "records"
            else:
                nxt = paginator.next(parts, PageInfo(fetched.response, body, len(records), number))
                total, kind = self._reported_total(body) if nxt is None else (None, "records")
            yield Page(
                number,
                str(fetched.response.url),
                fetched.response.status_code,
                records,
                next_parts=nxt,
                reported_total=total,
                total_kind=kind,
                headers=dict(fetched.response.headers),
                poisoned=poisoned,
            )
            parts = nxt

    def _raw(self, fetched: Fetched) -> str:
        """The page as text, kept in case it turns out to be a poison page."""
        if fetched.path is None:
            return fetched.response.content.decode("utf-8", errors="replace")
        with fetched.path.open("rb") as fh:
            return fh.read(self._raw_bytes).decode("utf-8", errors="replace")

    def _reported_total(self, body: Any) -> tuple[int | None, str]:
        """The API's total from the last page (SPEC §3.8): `reconcile_total.path`, else the paginator's."""
        check = self.stream.integrity.reconcile_total
        if check is None or body is None or not isinstance(body, Mapping | list):
            return None, "records"
        path, kind = check.path, "records"
        if path is None:
            path = getattr(self.stream.paginate, "total_path", None)
        if path is None:
            path, kind = getattr(self.stream.paginate, "total_pages_path", None), "pages"
        if not path:
            return None, kind
        try:
            value = jmespath.search(path, body)
        except jmespath.exceptions.JMESPathError:
            return None, kind
        if isinstance(value, bool) or not isinstance(value, int | float | str):
            return None, kind
        try:
            return int(value), kind
        except ValueError:
            return None, kind

    async def _send(self, parts: RequestParts, conditional: str, download: bool) -> Fetched:
        if not download:
            return await self.client.send(self.client.build(parts), conditional=conditional)
        handle, name = tempfile.mkstemp(prefix="due-", suffix=".download", dir=self.workdir)
        os.close(handle)  # we reopen it for streaming; an open handle blocks deletion on Windows
        target = Path(name)
        return await self.client.send(self.client.build(parts), conditional=conditional, stream_to=target)

    def _decode(self, fetched: Fetched, ctx: Mapping[str, Any]) -> tuple[Any, list[dict[str, Any]]]:
        s = self.stream
        response = fetched.response
        if s.decode.format == "hook" and s.decode.hook:
            raw = fetched.path.read_bytes() if fetched.path else response.content
            return None, list(normalize(load_hook(s.decode.hook, self.root)(raw, ctx), s.scalar_field))
        if fetched.path is None and s.decode.format in ("auto", "json") and s.decode.archive is None:
            body = _json_body(response)
            if body is not None:
                self._raise_graphql_errors(body)
                return body, list(normalize(select_json(body, s.records), s.scalar_field))
        source = fetched.path if fetched.path is not None else response.content
        try:
            inp = DecodeInput(source, response.headers.get("content-type"), str(response.url))
            records = list(decode_records(inp, s.decode, s.records, s.scalar_field))
        finally:
            if fetched.path is not None:
                fetched.path.unlink(missing_ok=True)
        return None, records

    def _raise_graphql_errors(self, body: Any) -> None:
        if self.stream.type != "graphql" or not isinstance(body, dict) or not body.get("errors"):
            return
        if body.get("data"):
            return  # partial data: keep it; errors are visible in the raw response
        messages = [str(e.get("message", e)) if isinstance(e, dict) else str(e) for e in body["errors"]]
        cap = int(builtin_defaults()["internal"]["http"]["error_body_chars"])
        raise SourceError(f"GraphQL errors: {'; '.join(messages)[:cap]}")

    # ------------------------------------------------------------ report APIs

    async def _report(self, ctx: dict[str, Any], window: Window | None) -> AsyncGenerator[Page, None]:
        steps = self.stream.steps
        assert steps is not None  # guaranteed by Stream validation
        r = self.client.renderer
        engine = r.engine
        clock = self.client.clock

        async def call(step_request: m.Request, *, download: bool = False) -> Fetched:
            parts = r.request(step_request, ctx)
            if step_request is steps.create.request:
                extra = incremental_params(self.stream, window)
                parts = replace(parts, params={**parts.params, **extra})
            return await self._send(parts, "none", download)

        def remember(name: str, fetched: Fetched, extract: Mapping[str, str] | None) -> Any:
            body = _json_body(fetched.response)
            out: dict[str, Any] = dict(body) if isinstance(body, dict) else {"body": body}
            for key, path in (extract or {}).items():
                out[key] = jmespath.search(path, body)
            ctx["steps"][name] = out
            return body

        remember("create", await call(steps.create.request), steps.create.extract)
        last_body: Any = None
        if steps.poll is not None:
            poll = steps.poll
            deadline = clock.monotonic() + poll.timeout.total_seconds()
            while True:
                last_body = remember("poll", await call(poll.request), poll.extract)
                scope = {
                    **(last_body if isinstance(last_body, dict) else {}),
                    "body": last_body,
                    "steps": ctx["steps"],
                }
                if poll.fail_if and _condition(engine, poll.fail_if, scope):
                    raise SourceError(f"report failed: condition {poll.fail_if!r} is true")
                if _condition(engine, poll.until, scope):
                    break
                if clock.monotonic() >= deadline:
                    raise SourceError(f"report not ready after {poll.timeout}; condition {poll.until!r}")
                await clock.sleep(poll.interval.total_seconds())
        if steps.download is not None:
            fetched = await call(steps.download.request, download=True)
            _, records = self._decode(fetched, ctx)
        else:
            records = list(normalize(select_json(last_body, self.stream.records), self.stream.scalar_field))
        self.client.limits.count_page()
        self.client.limits.count_records(len(records))
        yield Page(1, "report", 200, records)  # due: allow-literal — synthetic status for a completed report


def _condition(engine: Any, expression: str, scope: Mapping[str, Any]) -> bool:
    """A poll condition's truth; one that cannot be evaluated on this response is a clear source error."""
    try:
        return bool(engine.evaluate(expression, scope))
    except Exception as exc:  # any template or type error in a user condition
        raise SourceError(f"poll condition {expression!r} could not be evaluated: {exc}") from exc


def dumps_record(record: Mapping[str, Any]) -> str:
    """Compact JSON for previews and NDJSON (dates and other objects become strings)."""
    return json.dumps(record, ensure_ascii=False, default=str, separators=(",", ":"))
