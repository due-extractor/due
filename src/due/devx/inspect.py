"""`due doctor` (live checks) and `due discover` (field inventory and suggestions), plan §4.8.

Both read a few real pages of one stream (the first partition, the first window) and write nothing.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from due.devx.analyze import FieldStat, field_stats, suggest_cursor, suggest_pii, suggest_primary_key
from due.errors import AuthError, ConfigError, DueError, HttpError, Issue, PaginationLoop
from due.http.client import HttpClient
from due.http.limits import LimitTracker
from due.preview import _collect, _pick_partition, _resolver
from due.run.records import MISSING, get_path, record_key
from due.sources import Page, StreamExtractor
from due.sources.window import initial_window, partition_slug, partitions
from due.spec import models as m
from due.spec.loader import LoadedProject, builtin_defaults
from due.spec.templating import TemplateEngine


def _settings() -> dict[str, Any]:
    devx: dict[str, Any] = builtin_defaults()["internal"]["devx"]
    return devx


@dataclass
class Sample:
    source: str
    stream: str
    spec: m.Stream
    pages: list[Page] = field(default_factory=list)
    more: bool = False
    """The paginator wanted another page after the cap."""
    error: DueError | None = None
    partition: str | None = None
    window: str | None = None

    @property
    def records(self) -> list[dict[str, Any]]:
        return [r for p in self.pages for r in p.records]


def _split(project: LoadedProject, selection: str) -> tuple[str, str]:
    src_name, _, stream_name = selection.partition(".")
    if src_name not in project.sources or stream_name not in project.sources[src_name].streams:
        available = [f"{s}.{n}" for s, v in project.sources.items() for n in v.streams]
        raise ConfigError([Issue(f"unknown stream '{selection}'; available: {', '.join(available)}")])
    return src_name, stream_name


async def sample(
    project: LoadedProject,
    selection: str,
    max_pages: int,
    *,
    env: Mapping[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    now: datetime | None = None,
) -> Sample:
    """Up to `max_pages` pages. `now` freezes templates and windows (cassette replay)."""
    src_name, stream_name = _split(project, selection)
    src = project.sources[src_name]
    stream = src.streams[stream_name].spec
    resolver = _resolver(project, env)
    at = now or datetime.now(UTC)
    engine = TemplateEngine(clock=lambda: at) if now else TemplateEngine()
    out = Sample(src_name, stream_name, stream)
    options = partitions(stream)
    partition = _pick_partition(options, None)
    out.partition = partition_slug(partition)
    window = initial_window(stream, engine, at)
    out.window = window.id if window else None
    parents = None
    if stream.parent is not None:
        parents = (
            await _collect(project, src, stream.parent.stream, max_pages, resolver, None, 1, transport)
        ).records
    async with HttpClient(
        src.spec,
        resolver=resolver,
        engine=engine,
        vars=project.project.vars,
        project_root=project.root,
        transport=transport,
    ) as client:
        client.limits = LimitTracker(stream.limits, client.clock)
        extractor = StreamExtractor(stream_name, stream, client, vars=project.project.vars, root=project.root)
        pages = (
            extractor.pages_for_parents(parents[:max_pages], partition=partition, window=window)
            if parents is not None
            else extractor.pages(partition=partition, window=window)
        )
        try:
            async with aclosing(pages) as stream_pages:
                async for page in stream_pages:
                    out.pages.append(page)
                    if len(out.pages) >= max_pages:
                        out.more = page.next_parts is not None
                        break
        except DueError as exc:
            out.error = exc
    return out


# ---------------------------------------------------------------- doctor


@dataclass
class Check:
    name: str
    status: str  # pass | warn | fail | info
    detail: str


def _keys(records: list[dict[str, Any]], stream: m.Stream) -> list[Any]:
    keys = [record_key(r, stream.primary_key) for r in records]
    return [k for k in keys if k is not MISSING and k is not None]


def _rate_headroom(headers: Mapping[str, str] | None) -> Check:
    if not headers:
        return Check("rate limit", "info", "no response headers to read")
    lowered = {k.lower(): v for k, v in headers.items()}
    remaining = lowered.get("x-ratelimit-remaining") or lowered.get("ratelimit-remaining")
    limit = lowered.get("x-ratelimit-limit") or lowered.get("ratelimit-limit")
    if remaining is None:
        return Check("rate limit", "info", "the API sends no rate-limit headers; rate_limit settings apply")
    try:
        left, cap = float(remaining), float(limit) if limit else None
    except ValueError:
        return Check("rate limit", "info", f"remaining {remaining}")
    fraction = float(builtin_defaults()["internal"]["http"]["ratelimit_remaining_fraction"])
    if cap and left < cap * fraction:
        return Check("rate limit", "warn", f"only {left:,.0f} of {cap:,.0f} requests left in this window")
    return Check("rate limit", "pass", f"{left:,.0f}" + (f" of {cap:,.0f}" if cap else "") + " requests left")


async def doctor(
    project: LoadedProject,
    selection: str,
    *,
    env: Mapping[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[Sample, list[Check]]:
    cap = int(_settings()["doctor_pages"])
    first = await sample(project, selection, cap, env=env, transport=transport)
    stream, checks = first.spec, []
    err = first.error
    if isinstance(err, AuthError):
        return first, [Check("auth", "fail", str(err))]
    if isinstance(err, HttpError) and not first.pages:
        return first, [Check("request", "fail", str(err))]
    checks.append(Check("auth", "pass", "requests are accepted" if first.pages else "no request completed"))
    records = first.records
    page_one = first.pages[0].records if first.pages else []
    if page_one:
        checks.append(
            Check(
                "records",
                "pass",
                f"{len(page_one)} record(s) on page 1 (selector {stream.records or 'auto'})",
            )
        )
    else:
        checks.append(
            Check("records", "warn", "page 1 has no records: check `records`, auth scope or the window")
        )
    if stream.primary_key:
        missing = sum(1 for r in records if record_key(r, stream.primary_key) is MISSING)
        status = "fail" if missing else "pass"
        checks.append(
            Check(
                "primary key",
                status,
                f"{', '.join(stream.primary_key)} missing in {missing} of {len(records)}"
                if missing
                else f"{', '.join(stream.primary_key)} present in all {len(records)} sampled",
            )
        )
    else:
        checks.append(Check("primary key", "warn", "no primary_key: dedup, CDC and diff need one"))
    if stream.incremental is not None:
        cursor = stream.incremental.cursor_field
        missing = sum(1 for r in records if get_path(r, cursor) in (MISSING, None))
        checks.append(
            Check(
                "cursor field",
                "fail" if missing else "pass",
                f"'{cursor}' missing in {missing} of {len(records)}"
                if missing
                else f"'{cursor}' present in all sampled",
            )
        )
    if isinstance(err, PaginationLoop):
        checks.append(Check("pagination", "fail", str(err)))
    elif err is not None:
        checks.append(Check("pagination", "fail", f"stopped on page {len(first.pages) + 1}: {err}"))
    elif first.more:
        checks.append(
            Check(
                "pagination",
                "pass",
                f"advanced through {len(first.pages)} pages and has more (stopped at the doctor cap)",
            )
        )
    else:
        checks.append(Check("pagination", "pass", f"ended by itself after {len(first.pages)} page(s)"))
    keys = _keys(records, stream)
    repeated = [k for k, n in Counter(keys).items() if n > 1]
    if stream.primary_key and len(first.pages) > 1:
        checks.append(
            Check(
                "page overlap",
                "warn" if repeated else "pass",
                f"{len(repeated)} key(s) appear on more than one page (dedup will drop them)"
                if repeated
                else "no key repeats across the sampled pages",
            )
        )
    if stream.primary_key and page_one and not isinstance(stream.paginate, m.CursorPaginator):
        again = await sample(project, selection, 1, env=env, transport=transport)
        second = _keys(again.records, stream)
        same = second == _keys(page_one, stream)
        checks.append(
            Check(
                "stable order",
                "pass" if same else "warn",
                "page 1 came back in the same order"
                if same
                else "page 1 changed between two identical requests: offset/page pagination can miss or "
                "repeat records; prefer cursor or time-window pagination, or a sort parameter",
            )
        )
    checks.append(_rate_headroom(first.pages[-1].headers if first.pages else None))
    totals = [p.reported_total for p in first.pages if p.reported_total is not None]
    if stream.integrity.reconcile_total is not None:
        if totals:
            checks.append(
                Check(
                    "reported total", "pass", f"the API reports {totals[-1]}; reconcile_total will compare it"
                )
            )
        elif first.more:
            checks.append(
                Check("reported total", "info", "read from the last page; compared during a full run")
            )
        else:
            checks.append(
                Check("reported total", "warn", "no total found on the last page: check reconcile_total.path")
            )
    return first, checks


# ---------------------------------------------------------------- discover


@dataclass
class Discovery:
    sample: Sample
    stats: dict[str, FieldStat]
    primary_key: str | None
    cursor: tuple[str, str] | None
    pii: dict[str, str]


async def discover(
    project: LoadedProject,
    selection: str,
    *,
    pages: int | None = None,
    env: Mapping[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> Discovery:
    taken = await sample(
        project, selection, pages or int(_settings()["discover_pages"]), env=env, transport=transport
    )
    if taken.error is not None and not taken.pages:
        raise taken.error
    stats = field_stats(taken.records)
    detectors = tuple(project.project.pii.detect) or ("email", "phone", "card", "token", "ip")
    return Discovery(
        taken, stats, suggest_primary_key(stats), suggest_cursor(stats), suggest_pii(stats, detectors)
    )
