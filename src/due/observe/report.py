"""Self-contained HTML report per run (`observe.report`), written next to the run summary.

No scripts, no external assets: it opens from a lake bucket or a laptop alike.
"""

from __future__ import annotations

from html import escape
from typing import Any

from due import __version__
from due._brand import BYLINE, PRODUCT, TAGLINE
from due.units import format_seconds

_STATUS_CLASS = {
    "committed": "ok",
    "up_to_date": "ok",
    "planned": "muted",
    "skipped": "warn",
    "limit": "warn",
    "failed": "bad",
}
_SEVERITY_CLASS = {"error": "bad", "warning": "warn", "info": "muted"}

_CSS = """
:root{--bg:#fbfbfa;--fg:#1d1d1b;--muted:#6b6b66;--line:#e4e3df;--ok:#1f7a4d;--warn:#9a6100;--bad:#b42318;--card:#fff}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--fg:#ecebe8;--muted:#a3a29c;--line:#2f2e2b;--ok:#5cc28d;--warn:#e0a53a;--bad:#f07a6e;--card:#1e1e1c}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1180px;margin:0 auto;padding:28px 16px 48px}h1{font-size:22px;margin:0}h2{font-size:16px;margin:32px 0 10px}
.byline{color:var(--muted);font-size:12px}.meta{display:flex;flex-wrap:wrap;gap:8px 24px;margin:14px 0 0;color:var(--muted)}
.meta b{color:var(--fg);font-weight:600}.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-top:20px}
.tile{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px}.tile .n{font-size:22px;font-weight:650}
.tile .l{color:var(--muted);font-size:12px}.scroll{overflow-x:auto;border:1px solid var(--line);border-radius:10px;background:var(--card)}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}th,td{padding:7px 10px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{font-size:12px;color:var(--muted);font-weight:600;white-space:nowrap}tr:last-child td{border-bottom:0}td.num{text-align:right}
.ok{color:var(--ok)}.warn{color:var(--warn)}.bad{color:var(--bad)}.muted{color:var(--muted)}code{font-size:12px}
footer{margin-top:36px;color:var(--muted);font-size:12px}
"""


def _cell(value: Any, cls: str = "") -> str:
    attr = f' class="{cls}"' if cls else ""
    return f"<td{attr}>{escape('' if value is None else str(value))}</td>"


def _mb(value: Any) -> str:
    return f"{value:,.0f} MB" if isinstance(value, int | float) else "-"


def _secs(value: Any) -> str:
    return format_seconds(float(value)) if isinstance(value, int | float) else "-"


def _requests(cost: dict[str, Any]) -> str:
    if "requests" not in cost:
        return "-"
    throttled = int(cost.get("throttled", 0))
    return f"{cost['requests']:,}" + (f" ({throttled:,})" if throttled else "")


def render(summary: dict[str, Any], project: str) -> str:
    units: list[dict[str, Any]] = summary.get("units", [])
    events: list[dict[str, Any]] = summary.get("events", [])
    written = sum(int((u.get("counts") or {}).get("written", 0)) for u in units)
    fetched = sum(int((u.get("counts") or {}).get("fetched", 0)) for u in units)
    failed = sum(1 for u in units if u.get("status") == "failed")
    code = int(summary.get("exit_code", 0))
    outcome = ("Succeeded", "ok") if code == 0 else ("Failed", "bad")
    tiles = [
        (outcome[0], "outcome", outcome[1]),
        (str(len(units)), "units", ""),
        (f"{written:,}", "records written", ""),
        (f"{fetched:,}", "records fetched", ""),
        (str(failed), "failed units", "bad" if failed else ""),
        (_mb((summary.get("cost") or {}).get("peak_mb")), "peak memory", ""),
        (str(sum(1 for e in events if e.get("severity") in ("error", "warning"))), "warnings & errors", ""),
    ]
    tile_html = "".join(
        f'<div class="tile"><div class="n {cls}">{escape(n)}</div><div class="l">{escape(label)}</div></div>'
        for n, label, cls in tiles
    )
    rows = []
    for u in units:
        c = u.get("counts") or {}
        checks = ", ".join(f"{i.get('check')}: {i.get('status')}" for i in u.get("integrity", []))
        rows.append(
            "<tr>"
            + _cell(f"{u.get('source')}.{u.get('stream')}")
            + _cell(u.get("partition") or "")
            + _cell(u.get("window"))
            + _cell(u.get("status"), _STATUS_CLASS.get(str(u.get("status")), ""))
            + "".join(
                _cell(c.get(k, ""), "num")
                for k in ("fetched", "written", "inserted", "updated", "skipped_overlap", "rejected", "pages")
            )
            + _cell(_mb((u.get("cost") or {}).get("peak_mb")), "num")
            + _cell((u.get("cost") or {}).get("cpu_s", ""), "num")
            + _cell(_secs((u.get("cost") or {}).get("wall_s")), "num")
            + _cell(_requests(u.get("cost") or {}), "num")
            + _cell(checks)
            + _cell(u.get("error") or "", "bad" if u.get("error") else "")
            + "</tr>"
        )
    event_rows = "".join(
        "<tr>"
        + _cell(e.get("severity"), _SEVERITY_CLASS.get(str(e.get("severity")), ""))
        + _cell(e.get("event"))
        + _cell(".".join(x for x in (e.get("source"), e.get("stream")) if x) or "run")
        + _cell(e.get("partition") or "")
        + _cell(e.get("message"))
        + "</tr>"
        for e in events
    )
    alerts = summary.get("alerts") or {}
    sent = ", ".join(f"{k} ({v})" for k, v in (alerts.get("sent") or {}).items()) or "none"
    warnings = "".join(f"<li>{escape(str(w))}</li>" for w in summary.get("warnings", []))
    run_id = escape(str(summary.get("run_id")))
    head = [
        "stream",
        "partition",
        "window",
        "status",
        "fetched",
        "written",
        "ins",
        "upd",
        "skipped",
        "rejected",
        "pages",
        "peak memory",
        "CPU s",
        "time",
        "requests (429)",
        "integrity",
        "error",
    ]
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>DUE run {run_id}</title><style>{_CSS}</style></head>
<body><main>
<h1>{escape(PRODUCT)} run report · {escape(project)}</h1>
<div class="byline">{escape(TAGLINE)} · {escape(BYLINE)}</div>
<div class="meta"><span>run <b><code>{run_id}</code></b></span><span>profile <b>{escape(str(summary.get("profile")))}</b></span>
<span>started <b>{escape(str(summary.get("started_at")))}</b></span><span>finished <b>{escape(str(summary.get("finished_at")))}</b></span>
<span>exit code <b>{code}</b></span><span>DUE <b>{escape(str(summary.get("due_version")))}</b></span></div>
<div class="tiles">{tile_html}</div>
<h2>Units</h2><div class="scroll"><table><thead><tr>{"".join(f"<th>{h}</th>" for h in head)}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>
<h2>Events</h2><div class="scroll"><table><thead><tr><th>severity</th><th>event</th><th>where</th><th>partition</th><th>message</th></tr></thead>
<tbody>{event_rows or '<tr><td colspan="5" class="muted">No events.</td></tr>'}</tbody></table></div>
<h2>Alerts</h2><p>Sent to: {escape(sent)} · suppressed by throttle: {int(alerts.get("suppressed", 0))}</p>
{f"<h2>Warnings</h2><ul>{warnings}</ul>" if warnings else ""}
<footer>{escape(PRODUCT)} {escape(__version__)} · {escape(BYLINE)}</footer>
</main></body></html>
"""
