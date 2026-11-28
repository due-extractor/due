"""Alert rules, throttling and the seven channels (SPEC alerts, plan §4.7).

Each channel gets at most one message per run, listing that run's matching events (most severe
first). A rule's `throttle` suppresses an identical alert (same rule, event, stream, partition and
check/field) sent within that period; the last-sent times live in the lake, so throttling works
across runs and machines. Delivery problems are reported as warnings: an alert never fails a run.
"""

from __future__ import annotations

import asyncio
import smtplib
import ssl
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.message import EmailMessage
from typing import Any

import httpx

from due import __version__
from due._brand import version_line
from due.lake.store import Store
from due.observe.events import RANK, Event
from due.secrets import SecretResolver
from due.spec import models as m
from due.spec.loader import builtin_defaults
from due.units import parse_duration


def _settings() -> dict[str, Any]:
    observe: dict[str, Any] = builtin_defaults()["internal"]["observe"]
    return observe


@dataclass
class Delivery:
    sent: dict[str, int] = field(default_factory=dict)
    """Channel name → number of events in the message that went out."""
    suppressed: int = 0
    """Events held back by a rule's throttle."""
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"sent": self.sent, "suppressed": self.suppressed, "warnings": self.warnings}


def throttle_key(rule_index: int, e: Event) -> str:
    detail = e.data.get("check") or e.data.get("field") or ""
    return f"{rule_index}|{e.event}|{e.source}.{e.stream}|{e.partition or ''}|{detail}"


def route(
    alerts: m.Alerts, events: list[Event], sent_at: dict[str, str], now: datetime
) -> tuple[dict[str, list[Event]], list[str], int]:
    """Channel → events to send, the throttle keys being used, and how many were suppressed."""
    per_channel: dict[str, list[Event]] = {}
    keys: list[str] = []
    suppressed = 0
    for i, rule in enumerate(alerts.rules):
        if rule.enabled is False:
            continue
        window = parse_duration(rule.throttle) if rule.throttle else None
        for e in events:
            if e.event not in rule.on:
                continue
            key = throttle_key(i, e)
            last = sent_at.get(key)
            if window and last and now - datetime.fromisoformat(last) < window:
                suppressed += 1
                continue
            if window:
                keys.append(key)
            for name in rule.channels:
                bucket = per_channel.setdefault(name, [])
                if e not in bucket:  # several rules may route the same event to one channel
                    bucket.append(e)
    for bucket in per_channel.values():
        bucket.sort(key=lambda e: (RANK.get(e.severity, len(RANK)), e.ts))
    return per_channel, keys, suppressed


# ---------------------------------------------------------------- message text


def render_text(run_id: str, project: str, events: list[Event], branding: bool, markdown: bool = True) -> str:
    cap = int(_settings()["max_events_per_message"])
    worst = events[0].severity if events else "info"
    bold = "*" if markdown else ""
    lines = [f"{bold}DUE · {project}{bold} · run {run_id} · {len(events)} event(s), worst: {worst}"]
    for e in events[:cap]:
        lines.append(f"• [{e.severity}] {e.event} · {e.where}: {e.message}")
    if len(events) > cap:
        lines.append(f"• … and {len(events) - cap} more (see the run report)")
    if branding:
        lines.append(f"_{version_line(__version__)}_" if markdown else version_line(__version__))
    return "\n".join(lines)


def _clip(text: str, kind: str) -> str:
    limit = int(_settings()["max_chars"].get(kind, len(text)))
    return text if len(text) <= limit else text[: limit - 1] + "…"


def payload(
    kind: str, channel: Any, run_id: str, project: str, events: list[Event], branding: bool, secret: str
) -> tuple[str, dict[str, Any]]:
    """(url, json body) for the HTTP channels. `secret` is the resolved webhook / routing key."""
    text = render_text(run_id, project, events, branding)
    if kind == "slack":
        body: dict[str, Any] = {"text": _clip(text, kind)}
        if channel.channel:
            body["channel"] = channel.channel
        return secret, body
    if kind == "teams":  # Workflows / Power Automate webhooks expect an Adaptive Card
        card = {
            "type": "AdaptiveCard",
            "version": "1.4",
            "body": [{"type": "TextBlock", "text": _clip(text, kind), "wrap": True}],
        }
        return secret, {
            "type": "message",
            "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive", "content": card}],
        }
    if kind == "gchat":
        return secret, {"text": _clip(text, kind)}
    if kind == "discord":
        return secret, {"content": _clip(text, kind)}
    if kind == "pagerduty":
        worst = events[0].severity if events else "info"
        return str(_settings()["pagerduty_url"]), {
            "routing_key": secret,
            "event_action": "trigger",
            "dedup_key": f"due-{project}-{run_id}",
            "payload": {
                "summary": _clip(
                    text.splitlines()[0] + (f" · {events[0].message}" if events else ""), "pagerduty"
                ),
                "source": f"due:{project}",
                "severity": worst if worst in ("error", "warning", "info") else "info",
                "custom_details": {"events": [e.as_dict() for e in events]},
            },
        }
    # generic webhook: structured, nothing clipped
    return secret, {
        "run_id": run_id,
        "project": project,
        "events": [e.as_dict() for e in events],
        "text": text if branding else render_text(run_id, project, events, False),
    }


def _send_email(
    channel: m.EmailChannel,
    run_id: str,
    project: str,
    events: list[Event],
    branding: bool,
    resolver: SecretResolver,
) -> None:
    smtp = channel.smtp
    password = resolver.resolve(smtp.password) if smtp.password else None
    user = resolver.resolve(smtp.user) if smtp.user else None
    msg = EmailMessage()
    worst = events[0].severity if events else "info"
    msg["Subject"] = f"[DUE] {project}: {len(events)} event(s), worst {worst} (run {run_id})"
    msg["From"] = channel.from_ or user or f"due@{smtp.host}"
    msg["To"] = ", ".join(channel.to)
    msg.set_content(render_text(run_id, project, events, branding, markdown=False))
    timeout = parse_duration(str(_settings()["send_timeout"])).total_seconds()
    if smtp.port == int(_settings()["smtp_ssl_port"]):
        with smtplib.SMTP_SSL(
            smtp.host, smtp.port, timeout=timeout, context=ssl.create_default_context()
        ) as server:
            if user and password:
                server.login(user, password)
            server.send_message(msg)
        return
    with smtplib.SMTP(smtp.host, smtp.port, timeout=timeout) as server:
        server.ehlo()
        if server.has_extn("starttls"):
            server.starttls(context=ssl.create_default_context())
            server.ehlo()
        if user and password:
            server.login(user, password)
        server.send_message(msg)


async def deliver(
    alerts: m.Alerts,
    events: list[Event],
    *,
    run_id: str,
    project: str,
    resolver: SecretResolver,
    store: Store | None,
    now: datetime,
    transport: httpx.AsyncBaseTransport | None = None,
) -> Delivery:
    report = Delivery()
    if not alerts.rules or not events:
        return report
    path = str(_settings()["throttle_file"])
    state: dict[str, str] = {}
    version = None
    if store is not None:
        raw, version = store.read_json(path)
        state = raw if isinstance(raw, dict) else {}
    per_channel, keys, report.suppressed = route(alerts, events, state, now)
    timeout = parse_duration(str(_settings()["send_timeout"])).total_seconds()
    async with httpx.AsyncClient(timeout=timeout, transport=transport) as client:
        for name, batch in per_channel.items():
            channel = alerts.channels[name]
            try:
                if isinstance(channel, m.EmailChannel):
                    await asyncio.to_thread(
                        _send_email, channel, run_id, project, batch, alerts.branding, resolver
                    )
                else:
                    secret = resolver.resolve(_secret_of(channel))
                    url, body = payload(
                        channel.type, channel, run_id, project, batch, alerts.branding, secret
                    )
                    headers = dict(getattr(channel, "headers", None) or {})
                    response = await client.post(url, json=body, headers=headers)
                    if response.status_code >= httpx.codes.BAD_REQUEST:
                        detail = response.text[
                            : int(builtin_defaults()["internal"]["http"]["error_body_chars"])
                        ]
                        raise RuntimeError(f"HTTP {response.status_code}: {detail}")
                report.sent[name] = len(batch)
            except Exception as exc:  # an alert never fails the run
                report.warnings.append(
                    resolver.redact(f"alert channel '{name}' ({channel.type}) failed: {exc}")
                )
    if keys and report.sent and store is not None:
        stamp = now.isoformat()
        state.update(dict.fromkeys(keys, stamp))
        longest = max(parse_duration(r.throttle) for r in alerts.rules if r.throttle)
        state = keep_recent(state, now, longest)
        try:
            if version is None:
                store.write_json(path, state)
            else:
                store.put_if_match(path, state, version)
        except Exception as exc:  # losing a throttle stamp only risks one repeated alert
            report.warnings.append(f"could not save the alert throttle state: {exc}")
    return report


def _secret_of(channel: Any) -> str:
    for attr in ("webhook", "routing_key", "url"):
        value = getattr(channel, attr, None)
        if value:
            return str(value)
    raise ValueError(f"channel type {channel.type} has no webhook/url/routing_key")


def keep_recent(state: dict[str, str], now: datetime, horizon: timedelta) -> dict[str, str]:
    """Drop throttle stamps older than the longest throttle (keeps the file small)."""
    return {k: v for k, v in state.items() if now - datetime.fromisoformat(v) < horizon}
