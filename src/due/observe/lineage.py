"""OpenLineage run events over HTTP (`observe.openlineage`), plus OpenTelemetry metrics (`observe.otel`).

One OpenLineage run per DUE run: job = the project, inputs = each extracted API stream,
outputs = each stream's lake location. START is sent when the run begins, COMPLETE or FAIL at
the end. Problems become run warnings, never failures.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from due.errors import MissingExtra
from due.spec.loader import builtin_defaults
from due.units import parse_duration


def _settings() -> dict[str, Any]:
    observe: dict[str, Any] = builtin_defaults()["internal"]["observe"]
    return observe


def run_uuid(run_id: str) -> str:
    """OpenLineage wants a UUID; derive a stable one from the ULID run id."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"due:run:{run_id}"))


def datasets(
    project: Any, selection: dict[str, list[str]], lake_url: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    inputs, outputs = [], []
    for src_name, names in selection.items():
        base = getattr(project.sources[src_name].spec, "base_url", None) or ""
        host = urlsplit(str(base)).netloc or src_name
        for name in names:
            inputs.append({"namespace": f"api://{host}", "name": f"{src_name}.{name}"})
            outputs.append({"namespace": lake_url, "name": f"{src_name}/{name}"})
    return inputs, outputs


def run_event(
    kind: str,
    *,
    run_id: str,
    job: str,
    inputs: list[dict[str, Any]],
    outputs: list[dict[str, Any]],
    message: str | None = None,
) -> dict[str, Any]:
    s = _settings()
    run: dict[str, Any] = {"runId": run_uuid(run_id), "facets": {}}
    if message:
        run["facets"]["errorMessage"] = {
            "_producer": s["openlineage_producer"],
            "_schemaURL": s["openlineage_error_facet"],
            "message": message,
            "programmingLanguage": "python",
        }
    return {
        "eventType": kind,
        "eventTime": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "producer": s["openlineage_producer"],
        "schemaURL": s["openlineage_schema"],
        "run": run,
        "job": {"namespace": "due", "name": job},
        "inputs": inputs,
        "outputs": outputs,
    }


async def send_lineage(
    url: str, event: dict[str, Any], transport: httpx.AsyncBaseTransport | None = None
) -> str | None:
    """POST one event; returns a warning on failure."""
    s = _settings()
    target = url.rstrip("/") + str(s["openlineage_path"])
    timeout = parse_duration(str(s["send_timeout"])).total_seconds()
    try:
        async with httpx.AsyncClient(timeout=timeout, transport=transport) as client:
            response = await client.post(target, json=event)
        if response.status_code >= httpx.codes.BAD_REQUEST:
            return f"OpenLineage {event['eventType']} rejected: HTTP {response.status_code}"
    except httpx.HTTPError as exc:
        return f"OpenLineage {event['eventType']} not sent: {exc}"
    return None


# ---------------------------------------------------------------- OpenTelemetry


def require_otel() -> None:
    import importlib.util

    for module in ("opentelemetry.sdk", "opentelemetry.exporter.otlp"):
        try:
            found = importlib.util.find_spec(module) is not None
        except ModuleNotFoundError:
            found = False
        if not found:
            raise MissingExtra("otel", "OpenTelemetry metrics (observe.otel)")


def export_metrics(
    endpoint: str | None, summary: dict[str, Any]
) -> None:  # pragma: no cover - needs a collector
    """Push run metrics once via OTLP: records written/fetched, units by status, run duration."""
    from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource

    reader = PeriodicExportingMetricReader(
        OTLPMetricExporter(endpoint=endpoint) if endpoint else OTLPMetricExporter()
    )
    provider = MeterProvider(
        metric_readers=[reader],
        resource=Resource.create({"service.name": str(_settings()["otel_service_name"])}),
    )
    record_metrics(provider.get_meter("due"), summary)
    provider.force_flush()
    provider.shutdown()


def record_metrics(meter: Any, summary: dict[str, Any]) -> None:
    written = meter.create_counter("due.records.written", unit="{record}")
    fetched = meter.create_counter("due.records.fetched", unit="{record}")
    units = meter.create_counter("due.units", unit="{unit}")
    duration = meter.create_histogram("due.run.duration", unit="s")
    peak = meter.create_histogram("due.unit.peak_memory", unit="MiBy")
    cpu = meter.create_histogram("due.unit.cpu_time", unit="s")
    requests = meter.create_counter("due.http.requests", unit="{request}")
    throttled = meter.create_counter("due.http.throttled", unit="{request}")
    for u in summary.get("units", []):
        attrs = {"source": u.get("source"), "stream": u.get("stream"), "status": u.get("status")}
        counts = u.get("counts") or {}
        written.add(int(counts.get("written", 0)), attrs)
        fetched.add(int(counts.get("fetched", 0)), attrs)
        units.add(1, attrs)
        cost = u.get("cost") or {}
        if isinstance(cost.get("peak_mb"), int | float):
            peak.record(float(cost["peak_mb"]), attrs)
        if isinstance(cost.get("cpu_s"), int | float):
            cpu.record(float(cost["cpu_s"]), attrs)
        requests.add(int(cost.get("requests", 0)), attrs)
        throttled.add(int(cost.get("throttled", 0)), attrs)
    started, finished = summary.get("started_at"), summary.get("finished_at")
    if started and finished:
        seconds = (datetime.fromisoformat(finished) - datetime.fromisoformat(started)).total_seconds()
        duration.record(seconds, {"exit_code": summary.get("exit_code")})
