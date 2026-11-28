"""M6: events, alert rules + throttling + channels, JSON logs, HTML report, runs/report, lineage, OTel."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from due.errors import MissingExtra
from due.http import FakeClock
from due.lake.store import FsspecStore
from due.observe import alerts as al
from due.observe import lineage
from due.observe.events import Event, collect
from due.run.runner import RunResult, UnitResult, run_project
from due.secrets import SecretResolver
from due.spec import models as m
from due.spec.loader import load_project
from tests.unit.test_m4 import T0, project_yaml, source, store_of

# ---------------------------------------------------------------- events


def _unit(status: str, **kw: Any) -> UnitResult:
    return UnitResult("src", "s", kw.pop("partition", None), "w1", status, **kw)


def test_collect_turns_results_into_events() -> None:
    result = RunResult("RUN1", "file:///lake", started_at="2026-11-28T06:00:00+00:00")
    result.units = [
        _unit("committed", superseded="OLD", attempt="NEW", events=[{"event": "pii.detected", "field": "m", "detector": "email", "action": "hash"}]),
        _unit("failed", error="boom"),
        _unit("failed", error="integrity check failed: x", events=[{"event": "integrity.failed", "check": "min_records", "message": "0 < 1"}]),
        _unit("limit", error="max_pages"),
        _unit("skipped", error="locked"),
    ]  # fmt: skip
    result.notices = [{"event": "lock.stale_taken", "source": "src", "stream": "s", "message": "took over"}]
    names = [e.event for e in collect(result)]
    assert names == [
        "run.started", "lock.stale_taken", "pii.detected", "commit.superseded", "stream.failed",
        "integrity.failed", "limit.exceeded", "lock.skipped", "run.failed",
    ]  # fmt: skip
    events = collect(result)
    assert events[0].ts == "2026-11-28T06:00:00Z" and events[-1].severity == "error"
    assert events[2].message == "field 'm' looks like email; applied hash" and events[2].where == "src.s"


# ---------------------------------------------------------------- routing + throttling


def _alerts(**overrides: Any) -> m.Alerts:
    spec = {
        "branding": True,
        "channels": {
            "chat": {"type": "slack", "webhook": "${HOOK:-https://hooks.test/slack}"},
            "page": {"type": "pagerduty", "routing_key": "${PD:-pd-key}"},
        },
        "rules": [
            {"on": ["run.failed", "integrity.failed"], "channels": ["chat", "page"]},
            {"on": ["integrity.failed", "pii.detected"], "channels": ["chat"], "throttle": "6h"},
            {"on": ["run.succeeded"], "channels": ["chat"], "enabled": False},
        ],
        **overrides,
    }
    return m.Alerts.model_validate(spec)


def test_route_matches_rules_dedupes_sorts_and_throttles() -> None:
    now = datetime(2026, 11, 28, 6, tzinfo=UTC)
    events = [
        Event("pii.detected", "R", "p", "src", "s", data={"field": "m"}),
        Event("integrity.failed", "R", "f", "src", "s", data={"check": "min_records"}),
        Event("run.failed", "R", "r"),
        Event("run.succeeded", "R", "ok"),
    ]
    per_channel, keys, suppressed = al.route(_alerts(), events, {}, now)
    assert [e.event for e in per_channel["chat"]] == ["integrity.failed", "run.failed", "pii.detected"]
    assert [e.event for e in per_channel["page"]] == ["integrity.failed", "run.failed"]
    assert suppressed == 0 and len(keys) == 2  # only the throttled rule records keys
    recent = dict.fromkeys(keys, (now - timedelta(hours=1)).isoformat())
    per_channel, _, suppressed = al.route(_alerts(), events, recent, now)
    assert suppressed == 2 and [e.event for e in per_channel["chat"]] == ["integrity.failed", "run.failed"]
    stale = dict.fromkeys(keys, (now - timedelta(hours=7)).isoformat())
    assert al.route(_alerts(), events, stale, now)[2] == 0


def test_payload_shapes_for_every_http_channel() -> None:
    events = [Event("run.failed", "R1", "x" * 3000)]
    shapes = {}
    for kind, extra in [
        ("slack", {"channel": "#data"}),
        ("teams", {}),
        ("gchat", {}),
        ("discord", {}),
        ("pagerduty", {}),
        ("webhook", {}),
    ]:
        channel = SimpleNamespace(type=kind, channel=extra.get("channel"))
        shapes[kind] = al.payload(kind, channel, "R1", "proj", events, True, "SECRET")
    assert shapes["slack"][0] == "SECRET" and shapes["slack"][1]["channel"] == "#data"
    assert "by Abhishek Manjunatha" in shapes["slack"][1]["text"]
    card = shapes["teams"][1]["attachments"][0]
    assert (
        card["contentType"] == "application/vnd.microsoft.card.adaptive"
        and card["content"]["type"] == "AdaptiveCard"
    )
    assert len(shapes["discord"][1]["content"]) <= 1900 and shapes["discord"][1]["content"].endswith("…")
    url, pd = shapes["pagerduty"]
    assert url.startswith("https://events.pagerduty.com") and pd["routing_key"] == "SECRET"
    assert (
        pd["payload"]["severity"] == "error"
        and len(pd["payload"]["summary"]) <= 1024
        and pd["dedup_key"] == "due-proj-R1"
    )
    assert shapes["webhook"][1]["events"][0]["event"] == "run.failed" and shapes["gchat"][1]["text"]


def test_deliver_posts_persists_throttle_and_survives_failing_channels() -> None:
    posts: list[tuple[str, dict[str, Any]]] = []

    def hook(r: httpx.Request) -> httpx.Response:
        posts.append((str(r.url), json.loads(r.content)))
        return httpx.Response(500, text="nope") if "pagerduty" in str(r.url) else httpx.Response(200)

    store = FsspecStore(f"memory://alerts-{uuid.uuid4().hex}")
    resolver = SecretResolver(env={})
    events = [
        Event("integrity.failed", "R", "f", "src", "s", data={"check": "c"}),
        Event("run.failed", "R", "r"),
    ]
    now = datetime(2026, 11, 28, 6, tzinfo=UTC)

    def go(when: datetime) -> al.Delivery:
        return asyncio.run(al.deliver(_alerts(), events, run_id="R", project="p", resolver=resolver, store=store,
                                      now=when, transport=httpx.MockTransport(hook)))  # fmt: skip

    first = go(now)
    assert first.sent == {"chat": 2} and "page" not in first.sent  # PagerDuty answered 500
    assert any("'page' (pagerduty) failed: HTTP 500" in w for w in first.warnings)
    assert {u for u, _ in posts} == {"https://hooks.test/slack", "https://events.pagerduty.com/v2/enqueue"}
    second = go(
        now + timedelta(hours=1)
    )  # integrity.failed is throttled for 6h on rule 2, still sent by rule 1
    assert second.suppressed == 1 and second.sent["chat"] == 2
    saved, _ = store.read_json("_due/alerts/throttle.json")
    assert isinstance(saved, dict) and len(saved) == 1


def test_email_channel_starttls_and_ssl(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class FakeSMTP:
        def __init__(self, host: str, port: int, **kw: Any) -> None:
            calls.append(f"connect {host}:{port}")

        def __enter__(self) -> FakeSMTP:
            return self

        def __exit__(self, *a: Any) -> None:
            calls.append("quit")

        def ehlo(self) -> None:
            calls.append("ehlo")

        def has_extn(self, name: str) -> bool:
            return name == "starttls"

        def starttls(self, **kw: Any) -> None:
            calls.append("starttls")

        def login(self, user: str, password: str) -> None:
            calls.append(f"login {user}")

        def send_message(self, msg: Any) -> None:
            calls.append(f"send to={msg['To']} subject={msg['Subject']}")

    monkeypatch.setattr(al.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(al.smtplib, "SMTP_SSL", FakeSMTP)
    spec = {"type": "email", "smtp": {"host": "smtp.test", "port": 587, "user": "bot", "password": "${PW:-pw}"},
            "to": ["a@x.test", "b@x.test"]}  # fmt: skip
    channel = m.EmailChannel.model_validate(spec)
    al._send_email(channel, "R1", "proj", [Event("run.failed", "R1", "boom")], True, SecretResolver(env={}))
    assert calls[:4] == ["connect smtp.test:587", "ehlo", "starttls", "ehlo"] and "login bot" in calls
    assert any(
        c.startswith("send to=a@x.test, b@x.test subject=[DUE] proj: 1 event(s), worst error") for c in calls
    )
    calls.clear()
    ssl_channel = m.EmailChannel.model_validate({**spec, "smtp": {**spec["smtp"], "port": 465}})  # type: ignore[dict-item]
    al._send_email(ssl_channel, "R1", "proj", [], False, SecretResolver(env={}))
    assert calls[0] == "connect smtp.test:465" and "starttls" not in calls


# ---------------------------------------------------------------- end to end


def _observed_project(make_project: Any, *, json_logs: bool = False, lineage_on: bool = True) -> Any:
    extra = (
        "alerts:\n"
        "  channels:\n"
        "    hook: { type: webhook, url: '${HOOK_URL:-https://hooks.test/due}', headers: { X-Team: data } }\n"
        "  rules:\n"
        "    - { on: [run.failed, integrity.failed, run.succeeded], channels: [hook] }\n"
        "observe:\n"
        f"  log_format: {'json' if json_logs else 'pretty'}\n"
        f"  openlineage: {{ enabled: {'true' if lineage_on else 'false'}, url: '${{OL_URL:-https://lineage.test}}' }}\n"
    )
    return make_project(
        project_yaml(extra=extra), {"demo.yaml": source("request: { path: /x }\nprimary_key: id")}
    )


def _run(root: Any, body: list[Any], notified: list[httpx.Request]) -> RunResult:
    project = load_project(root, env={})

    def notify(r: httpx.Request) -> httpx.Response:
        notified.append(r)
        return httpx.Response(200)

    return asyncio.run(
        run_project(project, env={}, transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body)),
                    clock=FakeClock(), now=T0, notify_transport=httpx.MockTransport(notify))
    )  # fmt: skip


def test_run_sends_alerts_lineage_and_writes_report(make_project: Any) -> None:
    root = _observed_project(make_project)
    notified: list[httpx.Request] = []
    ok = _run(root, [{"id": 1}], notified)
    urls = [str(r.url) for r in notified]
    assert urls == [
        "https://lineage.test/api/v1/lineage",
        "https://hooks.test/due",
        "https://lineage.test/api/v1/lineage",
    ]
    start, hook, complete = (json.loads(r.content) for r in notified)
    assert start["eventType"] == "START" and complete["eventType"] == "COMPLETE"
    assert start["run"]["runId"] == complete["run"]["runId"] == lineage.run_uuid(ok.run_id)
    assert complete["inputs"] == [{"namespace": "api://api.test", "name": "demo.items"}]
    assert complete["outputs"][0]["name"] == "demo/items" and complete["job"] == {
        "namespace": "due",
        "name": "t",
    }
    assert notified[1].headers["X-Team"] == "data" and hook["events"][-1]["event"] == "run.succeeded"
    summary = store_of(root).read_json(f"_due/runs/{ok.run_id}.json")[0]
    assert summary["alerts"]["sent"] == {"hook": 1} and summary["events"][0]["event"] == "run.started"
    html = (root / "lake" / "_due" / "runs" / f"{ok.run_id}.html").read_text(encoding="utf-8")
    assert ok.run_id in html and "by Abhishek Manjunatha" in html and "<script" not in html
    assert ok.report == f"_due/runs/{ok.run_id}.html"


def test_failed_run_sends_fail_lineage_with_the_error(make_project: Any) -> None:
    root = _observed_project(make_project)
    notified: list[httpx.Request] = []
    bad = _run(root, [], notified)  # full refresh, empty → min_records fails
    assert bad.exit_code == 1
    fail = json.loads(notified[-1].content)
    assert fail["eventType"] == "FAIL" and "min_records" in fail["run"]["facets"]["errorMessage"]["message"]
    hook = json.loads(notified[1].content)
    assert [e["event"] for e in hook["events"]] == ["integrity.failed", "run.failed"]


def test_cli_json_logs_runs_and_report(make_project: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    import due.run.runner as runner_mod
    from due.cli import main as cli_main
    from due.cli.main import app

    root = _observed_project(make_project, json_logs=True, lineage_on=False)
    real = runner_mod.run_project
    api = httpx.MockTransport(lambda r: httpx.Response(200, json=[{"id": 1}]))
    quiet = httpx.MockTransport(lambda r: httpx.Response(200))

    async def fake(project: Any, selection: Any = None, **kw: Any) -> Any:
        return await real(project, selection, env={}, transport=api, notify_transport=quiet, **kw)

    monkeypatch.setattr(runner_mod, "run_project", fake)
    monkeypatch.setattr(cli_main.out, "width", 220)
    cli = CliRunner()
    logged = cli.invoke(app, ["run", "-C", str(root)])
    assert logged.exit_code == 0, logged.stdout
    lines = [json.loads(line) for line in logged.stdout.splitlines() if line.startswith("{")]
    assert lines[0]["event"] == "run.started" and lines[-1]["event"] == "run.succeeded"
    run_id = lines[0]["run_id"]
    listed = cli.invoke(app, ["runs", "-C", str(root)])
    assert listed.exit_code == 0 and run_id in listed.stdout and "hook" in listed.stdout
    shown = cli.invoke(app, ["report", run_id, "-C", str(root)])
    assert shown.exit_code == 0 and shown.stdout.strip().endswith(f"{run_id}.html")
    missing = cli.invoke(app, ["report", "NOPE", "-C", str(root)])
    assert missing.exit_code != 0 and "no HTML report" in str(missing.exception)


# ---------------------------------------------------------------- OpenTelemetry


def test_otel_needs_the_extra_and_records_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib.util

    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    with pytest.raises(MissingExtra, match="otel"):
        lineage.require_otel()

    class Instrument:
        def __init__(self, name: str, seen: list[tuple[str, float, dict[str, Any]]]) -> None:
            self.name, self.seen = name, seen

        def add(self, value: float, attrs: dict[str, Any]) -> None:
            self.seen.append((self.name, value, attrs))

        record = add

    seen: list[tuple[str, float, dict[str, Any]]] = []
    meter = SimpleNamespace(
        create_counter=lambda name, unit: Instrument(name, seen),
        create_histogram=lambda name, unit: Instrument(name, seen),
    )
    summary = {
        "started_at": "2026-11-28T06:00:00+00:00", "finished_at": "2026-11-28T06:00:30+00:00", "exit_code": 0,
        "units": [{"source": "a", "stream": "b", "status": "committed", "counts": {"written": 5, "fetched": 6}}],
    }  # fmt: skip
    lineage.record_metrics(meter, summary)
    assert ("due.records.written", 5, {"source": "a", "stream": "b", "status": "committed"}) in seen
    assert ("due.run.duration", 30.0, {"exit_code": 0}) in seen
