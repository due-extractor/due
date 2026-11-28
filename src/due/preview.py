"""`due preview`: fetch the first N records of a stream, writing nothing (also used by the UI)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from due.errors import ConfigError, Issue
from due.http.client import HttpClient
from due.http.limits import LimitTracker
from due.secrets import SecretResolver
from due.sources import StreamExtractor
from due.sources.window import Window, initial_window, partition_slug, partitions
from due.spec.loader import EffectiveSource, LoadedProject
from due.spec.params import param_defaults
from due.spec.templating import TemplateEngine


@dataclass
class PreviewResult:
    source: str
    stream: str
    records: list[dict[str, Any]]
    pages: int = 0
    requests: int = 0
    partition: str | None = None
    window: str | None = None
    partitions_available: int = 1
    fields: list[str] = field(default_factory=list)


def _resolver(project: LoadedProject, env: Mapping[str, str] | None) -> SecretResolver:
    return SecretResolver(
        env=os.environ if env is None else env,
        dotenv=project.root / ".env",
        defaults=param_defaults(project.project.params),
    )


def _pick_partition(options: list[dict[str, Any]], wanted: Mapping[str, str] | None) -> dict[str, Any]:
    if not wanted:
        return options[0]
    for option in options:
        if all(str(option.get(k)) == v for k, v in wanted.items()):
            return option
    slugs = [partition_slug(o) for o in options]
    raise ConfigError([Issue(f"no partition matches {dict(wanted)}; available: {slugs}")])


async def _collect(
    project: LoadedProject,
    src: EffectiveSource,
    stream_name: str,
    limit: int,
    resolver: SecretResolver,
    partition_filter: Mapping[str, str] | None,
    depth: int = 0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> PreviewResult:
    eff = src.streams.get(stream_name)
    if eff is None:
        raise ConfigError([Issue(f"unknown stream '{stream_name}'; available: {', '.join(src.streams)}")])
    stream = eff.spec
    engine = TemplateEngine()
    result = PreviewResult(src.spec.name, stream_name, [])
    options = partitions(stream)
    if stream.matrix_from is not None and depth == 0:
        feeder = await _collect(
            project, src, stream.matrix_from.stream, limit, resolver, None, depth + 1, transport
        )
        options = [{stream.matrix_from.field: r.get(stream.matrix_from.field)} for r in feeder.records] or [
            {}
        ]
    partition = _pick_partition(options, partition_filter)
    result.partitions_available = len(options)
    result.partition = partition_slug(partition)
    window: Window | None = initial_window(stream, engine, datetime.now(UTC))
    result.window = window.id if window else None

    async with HttpClient(src.spec, resolver=resolver, engine=engine, vars=project.project.vars,
                          project_root=project.root, transport=transport) as client:  # fmt: skip
        client.limits = LimitTracker(stream.limits, client.clock)  # stream-level limits apply to previews too
        extractor = StreamExtractor(stream_name, stream, client, vars=project.project.vars, root=project.root)
        if stream.parent is not None and depth == 0:
            parents = await _collect(
                project, src, stream.parent.stream, limit, resolver, None, depth + 1, transport
            )
            pages = extractor.pages_for_parents(parents.records[:limit], partition=partition, window=window)
        else:
            pages = extractor.pages(partition=partition, window=window)
        async with aclosing(pages) as stream_pages:
            async for page in stream_pages:
                result.pages += 1
                result.records.extend(page.records)
                if len(result.records) >= limit:
                    break
        result.requests = client.limits.requests
    result.records = result.records[:limit]
    seen: dict[str, None] = {}
    for record in result.records:
        seen.update(dict.fromkeys(record))
    result.fields = list(seen)
    return result


async def preview(
    project: LoadedProject,
    selection: str,
    *,
    limit: int,
    partition: Mapping[str, str] | None = None,
    env: Mapping[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> PreviewResult:
    src_name, _, stream_name = selection.partition(".")
    src = project.sources.get(src_name)
    if src is None or not stream_name:
        available = [f"{s}.{n}" for s, v in project.sources.items() for n in v.streams]
        raise ConfigError([Issue(f"select a stream as 'source.stream'; available: {', '.join(available)}")])
    return await _collect(
        project, src, stream_name, limit, _resolver(project, env), partition, transport=transport
    )
