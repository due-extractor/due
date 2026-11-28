"""Observability (plan §4.7, LLD §4.10): events → alerts, HTML report, OpenLineage, OTel metrics.

Everything here runs after the data work and never changes a run's outcome: delivery problems
become run warnings.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx

from due.lake.store import Store
from due.observe.alerts import Delivery, deliver
from due.observe.events import Event, collect
from due.observe.lineage import datasets, export_metrics, require_otel, run_event, send_lineage
from due.observe.report import render
from due.secrets import SecretResolver
from due.spec.loader import builtin_defaults

__all__ = ["Delivery", "Event", "collect", "finish", "require_otel", "start"]


def _lineage_url(project: Any, resolver: SecretResolver) -> str | None:
    ol = project.project.observe.openlineage
    if not ol.enabled or not ol.url:
        return None
    return resolver.resolve(ol.url)


async def start(
    project: Any,
    chosen: dict[str, list[str]],
    run_id: str,
    lake_url: str,
    resolver: SecretResolver,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[str]:
    """OpenLineage START. Returns warnings."""
    url = _lineage_url(project, resolver)
    if url is None:
        return []
    inputs, outputs = datasets(project, chosen, lake_url)
    event = run_event("START", run_id=run_id, job=project.project.name, inputs=inputs, outputs=outputs)
    warning = await send_lineage(url, event, transport)
    return [resolver.redact(warning)] if warning else []


async def finish(
    project: Any,
    result: Any,
    summary: dict[str, Any],
    store: Store,
    resolver: SecretResolver,
    chosen: dict[str, list[str]],
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Collect events, deliver alerts, emit lineage and metrics, write the HTML report.

    Mutates `summary` (events, alerts, warnings) and `result` (events, warnings).
    """
    events = collect(result)
    result.events = [e.as_dict() for e in events]
    name = project.project.name
    delivery = await deliver(
        project.project.alerts,
        events,
        run_id=result.run_id,
        project=name,
        resolver=resolver,
        store=store,
        now=datetime.now(UTC),
        transport=transport,
    )
    result.warnings += delivery.warnings
    result.alerts = delivery.as_dict()
    observe = project.project.observe
    url = _lineage_url(project, resolver)
    if url is not None:
        inputs, outputs = datasets(project, chosen, result.lake)
        failed = result.exit_code != 0
        message = next((e.message for e in events if e.event in ("stream.failed", "integrity.failed")), None)
        event = run_event(
            "FAIL" if failed else "COMPLETE",
            run_id=result.run_id,
            job=name,
            inputs=inputs,
            outputs=outputs,
            message=message if failed else None,
        )
        warning = await send_lineage(url, event, transport)
        if warning:
            result.warnings.append(resolver.redact(warning))
    summary.update(events=result.events, alerts=delivery.as_dict(), warnings=result.warnings)
    if observe.otel.enabled:
        try:
            export_metrics(
                resolver.resolve(observe.otel.endpoint) if observe.otel.endpoint else None, summary
            )
        except Exception as exc:  # metrics never fail a run
            result.warnings.append(resolver.redact(f"OpenTelemetry export failed: {exc}"))
            summary["warnings"] = result.warnings
    if observe.report:
        path = str(builtin_defaults()["internal"]["observe"]["report_file"]).format(run_id=result.run_id)
        try:
            store.write_bytes(path, render(summary, name).encode("utf-8"))
            summary["report"] = path
            result.report = path
        except Exception as exc:
            result.warnings.append(f"HTML report not written: {exc}")
            summary["warnings"] = result.warnings
