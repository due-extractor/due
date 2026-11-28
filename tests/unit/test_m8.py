"""M8: `due ui`, the local web UI (ADR-008, UI_WIREFRAMES.md).

Security guard, the new-source wizard, the source editor, settings round-trips, live runs over
server-sent events, schedules, alerts and the JSON API. The network is a mock transport here; the
real-API checks run in the live session."""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
import types
import warnings
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from due.devx import init as drafting

with warnings.catch_warnings():  # Starlette 1.x nudges towards httpx2 for its test client
    warnings.simplefilter("ignore")
    from starlette.testclient import TestClient
from due.devx import schedule as devx_schedule
from due.run.runner import run_project
from due.spec.loader import load_project
from due.ui import drafts as d
from due.ui.app import create_app
from due.ui.security import allowed_hosts, is_loopback
from due.ui.settings import save_validated, set_values

BASE = "http://127.0.0.1:8765"
ORIGIN = {"origin": BASE}
HX = {**ORIGIN, "hx-request": "true"}
USERS = [
    {"id": i, "name": f"n{i}", "email": f"user{i}@example.com", "updated_at": f"2026-11-2{i}T10:00:00Z"}
    for i in range(1, 6)
]


def api(r: httpx.Request) -> httpx.Response:
    """A paged JSON API; with a token it demands `Bearer s3cret`."""
    auth = r.headers.get("authorization")
    if auth is not None and auth != "Bearer s3cret":
        return httpx.Response(401, json={"error": "bad token"})
    if r.url.path == "/hooks/alert":
        return httpx.Response(200, json={"ok": True})
    page = int(r.url.params.get("page", 1))
    return httpx.Response(200, json={"users": USERS[(page - 1) * 2 : page * 2], "total": len(USERS)})


PROJECT = """\
# hand-written comment that every save must keep
spec_version: 1
name: uitest
pii: { detect: [email] }
destination: { url: "file://./lake" }
profiles:
  dev:
    destination: { url: "file://./lake", format: ndjson }   # profile comment
alerts:
  channels:
    hook: { type: webhook, url: "${HOOK_URL}" }
  rules:
    - { on: [run.failed], channels: [hook] }
"""
SOURCE = """\
# source comment
spec_version: 1
source: { name: demo, base_url: "https://api.test" }
streams:
  users:
    request: { path: /users, params: { page: 1 } }
    records: users
    paginate: { type: page_number, param: page, size: 2 }
    primary_key: [id]
    pii: { fields: { email: hash } }
"""


def client(root: Path, transport: httpx.MockTransport | None = None) -> TestClient:
    app = create_app(root, token="tok", port=8765, transport=transport or httpx.MockTransport(api))
    c = TestClient(app, base_url=BASE, follow_redirects=False)
    assert c.get("/?token=tok").status_code == 303
    return c


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "due_project.yaml").write_text(PROJECT, encoding="utf-8")
    (tmp_path / "sources").mkdir()
    (tmp_path / "sources" / "demo.yaml").write_text(SOURCE, encoding="utf-8")
    return tmp_path


def wait_job(c: TestClient, job_id: str) -> dict[str, Any]:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        body: dict[str, Any] = c.get(f"/api/runs/{job_id}").json()
        if not body.get("running"):
            return body
        time.sleep(0.05)
    raise AssertionError("the background run did not finish")


def lis(html: str) -> list[str]:
    return [re.sub(r"<[^>]+>", "", x) for x in re.findall(r"<li>(.*?)</li>", html, flags=re.S)]


# ---------------------------------------------------------------- security


def test_guard_needs_loopback_host_token_cookie_and_same_origin(project: Path) -> None:
    app = create_app(project, token="tok", port=8765)
    anon = TestClient(app, base_url=BASE, follow_redirects=False)
    assert anon.get("/").status_code == 401
    assert anon.get("/?token=wrong").status_code == 401
    assert TestClient(app, base_url="http://evil.test:8765").get("/?token=tok").status_code == 421
    assert TestClient(app, base_url="http://127.0.0.1:9999").get("/?token=tok").status_code == 421
    login = anon.get("/runs?token=tok&x=1")
    assert login.status_code == 303 and login.headers["location"] == "/runs?x=1"
    cookie = login.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie and "tok" in cookie
    page = anon.get("/")
    assert page.status_code == 200
    assert "script-src 'self'" in page.headers["content-security-policy"]
    assert page.headers["x-frame-options"] == "DENY" and page.headers["referrer-policy"] == "no-referrer"
    assert anon.post("/project").status_code == 403  # no Origin
    assert anon.post("/project", headers={"origin": "http://evil.test"}).status_code == 403
    assert anon.post("/profile", headers={"referer": f"{BASE}/settings"}).status_code == 303
    anon.cookies.set("due_session", "forged")
    assert anon.get("/").status_code == 401
    assert is_loopback("127.0.0.1") and is_loopback("[::1]") and not is_loopback("0.0.0.0")
    assert "[::1]:8765" in allowed_hosts(8765) and "localhost:8765" in allowed_hosts(8765)


def test_pages_render_with_branding_and_vendored_assets(project: Path) -> None:
    c = client(project)
    for path in ("/", "/wizard", "/runs", "/schedules", "/settings", "/sources/demo"):
        r = c.get(path)
        assert r.status_code == 200, path
        assert "by Abhishek Manjunatha" in r.text and "local only" in r.text
    assert "demo" in c.get("/").text
    assert c.get("/sources/nope").status_code == 404
    assert c.get("/runs/nope").status_code == 404
    for asset in ("/static/due.css", "/static/due.js", "/static/vendor/htmx-2.0.4.min.js"):
        assert c.get(asset).status_code == 200
    assert "cdn" not in c.get("/").text.lower()


def test_home_without_a_project_offers_to_create_one(tmp_path: Path) -> None:
    c = client(tmp_path)
    assert "No DUE project here yet" in c.get("/").text
    assert c.post("/project", headers=ORIGIN).status_code == 303
    assert (tmp_path / "due_project.yaml").exists() and (tmp_path / "sources").is_dir()


# ---------------------------------------------------------------- wizard


def test_wizard_end_to_end_secret_never_in_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEMOAPI_TOKEN", raising=False)
    c = client(tmp_path)
    r = c.post(
        "/wizard",
        data={"mode": "url", "text": "https://api.test/users?page=1", "name": "demoapi"},
        headers=HX,
    )
    assert r.status_code == 200
    draft_id = r.headers["hx-push-url"].rsplit("/", 1)[1]
    assert "2 record(s) at &#39;users&#39;" in r.text
    url = f"/wizard/{draft_id}"

    r = c.post(
        url,
        data={
            "step": "auth",
            "auth_type": "bearer",
            "secret": "s3cret",
            "secret_store": "dotenv",
            "action": "probe",
        },
        headers=HX,
    )
    assert "✔ Preview" in r.text and "s3cret" not in r.text
    assert "${DEMOAPI_TOKEN}" in r.text

    form = {"step": "request", "stream": "users", "method": "GET", "path": "/users", "params": "page=1",
            "paginate_type": "page_number", "pg_param": "page", "pg_size": "2", "max_pages": "10", "action": "doctor"}  # fmt: skip
    r = c.post(url, data=form, headers=HX)
    statuses = re.findall(r'<td class="status (\w+)">', r.text)
    assert statuses and "fail" not in statuses

    r = c.post(
        url, data={"step": "records", "stream": "users", "records": "users", "action": "preview"}, headers=HX
    )
    assert "5 record(s) from 3 request(s)" in r.text and "user1@example.com" in r.text

    r = c.get(f"{url}?step=keys")
    assert "suggested: <code>id</code>" in r.text and "updated_at" in r.text
    keys = {"step": "keys", "stream": "users", "primary_key": "id", "load": "incremental",
            "cursor_field": "updated_at", "cursor_type": "iso8601", "start": "2026-11-01", "lookback": "1h"}  # fmt: skip
    c.post(url, data=keys, headers=HX)
    integrity = {"step": "integrity", "stream": "users", "pii__email": "mask", "chk_min_records": "on",
                 "chk_min_records_value": "1", "chk_min_records_action": "fail", "chk_reconcile_total": "on",
                 "chk_reconcile_total_action": "warn"}  # fmt: skip
    r = c.post(url, data=integrity, headers=HX)
    c.post(url, data={"step": "schedule", "schedule_kind": "daily"}, headers=HX)
    r = c.post(url, data={"step": "review", "action": "validate", "yaml": ""}, headers=HX)
    assert "spec valid" in r.text

    r = c.post(url, data={"step": "review", "action": "save", "yaml": ""}, headers=HX)
    assert "✔ Saved" in r.text, lis(r.text)
    saved = (tmp_path / "sources" / "demoapi.yaml").read_text(encoding="utf-8")
    assert "s3cret" not in saved and "${DEMOAPI_TOKEN}" in saved
    assert "cursor_field: updated_at" in saved and "email: mask" in saved and "min_records" in saved
    assert (tmp_path / ".env").read_text(encoding="utf-8").strip() == "DEMOAPI_TOKEN=s3cret"
    assert ".env" in (tmp_path / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert (tmp_path / "due_project.yaml").exists()  # created on first save

    r = c.post(url, data={"step": "review", "action": "save", "yaml": ""}, headers=HX)
    assert "already exists" in r.text
    r = c.post(url, data={"step": "review", "action": "save_run", "yaml": "", "overwrite": "yes"}, headers=HX)
    job_id = r.headers["hx-redirect"].rsplit("/", 1)[1]
    body = wait_job(c, job_id)
    assert body["summary"]["exit_code"] == 0, body
    unit = body["summary"]["units"][0]
    assert unit["status"] == "committed" and unit["counts"]["written"] == 5


def test_wizard_review_reports_yaml_and_validation_errors(tmp_path: Path) -> None:
    c = client(tmp_path)
    r = c.post("/wizard", data={"mode": "url", "text": "https://api.test/users?page=1"}, headers=HX)
    url = r.headers["hx-push-url"]
    r = c.post(url, data={"step": "review", "yaml": "a: [unclosed", "action": "validate"}, headers=HX)
    assert "YAML error" in r.text
    bad = "spec_version: 1\nsource: { name: x, base_url: https://api.test }\nstreams:\n  s:\n    request: { path: /u }\n    paginate: { type: warp }\n"
    r = c.post(url, data={"step": "review", "yaml": bad, "action": "save"}, headers=HX)
    assert "Fix these before saving" in r.text and "paginate" in r.text
    assert not (tmp_path / "sources" / "x.yaml").exists()
    r = c.post("/wizard", data={"mode": "url", "text": ""}, headers=HX)
    assert "Could not read that" in r.text
    assert c.get("/wizard/unknown").status_code == 303


def test_wizard_keyring_store_and_openapi_import(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stored: dict[tuple[str, str], str] = {}
    fake = types.ModuleType("keyring")
    fake.set_password = lambda service, name, value: stored.__setitem__((service, name), value)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "keyring", fake)
    c = client(tmp_path)
    r = c.post(
        "/wizard", data={"mode": "url", "text": "https://api.test/users?page=1", "name": "kr"}, headers=HX
    )
    url = r.headers["hx-push-url"]
    c.post(
        url,
        data={
            "step": "auth",
            "auth_type": "api_key",
            "api_key_in": "query",
            "api_key_name": "key",
            "secret": "k3y",
            "secret_store": "keyring",
        },
        headers=HX,
    )
    r = c.post(url, data={"step": "review", "action": "save", "yaml": ""}, headers=HX)
    assert "OS keyring" in r.text, lis(r.text)
    saved = (tmp_path / "sources" / "kr.yaml").read_text(encoding="utf-8")
    assert "${keyring:due/KR_API_KEY}" in saved and "k3y" not in saved
    assert stored == {("due", "KR_API_KEY"): "k3y"}

    spec = {
        "openapi": "3.0.0",
        "servers": [{"url": "https://api.test"}],
        "paths": {
            "/users": {
                "get": {
                    "responses": {
                        "200": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "array",
                                        "items": {
                                            "type": "object",
                                            "properties": {"id": {"type": "integer"}},
                                        },
                                    }
                                }
                            }
                        }
                    }
                }
            }
        },
    }
    r = c.post("/wizard", data={"mode": "openapi", "text": json.dumps(spec), "name": "oas"}, headers=HX)
    assert r.status_code == 200 and "users" in r.text


def test_draft_helpers() -> None:
    assert d.parse_pairs("a=1\n# c\nb: x\n\nneg=-2") == {"a": 1, "b": "x", "neg": -2}
    assert d.format_pairs({"a": 1}) == "a=1"
    sd = drafting.SourceDraft("s", "https://api.test", "--from-url")
    sd.streams.append(drafting.StreamDraft("items", "/items", primary_key="id", pii={"mail": "email"}))
    draft = d.new_draft(sd)
    assert draft.spec["streams"]["items"]["primary_key"] == ["id"]
    assert draft.spec["streams"]["items"]["pii"] == {"fields": {"mail": "hash"}}
    d.apply(draft, "auth", {"auth_type": ["basic"], "username": ["me"], "secret": ["pw"]})
    assert draft.source["auth"] == {"type": "basic", "password": "${S_PASSWORD}", "username": "me"}
    d.apply(draft, "auth", {"auth_type": ["basic"], "username": ["me"], "secret": [""]})
    assert draft.source["auth"]["password"] == "${S_PASSWORD}"  # kept when left empty
    d.apply(draft, "auth", {"auth_type": ["none"]})
    assert "auth" not in draft.source
    d.apply(
        draft,
        "request",
        {
            "method": ["POST"],
            "path": ["/q"],
            "paginate_type": ["cursor"],
            "pg_cursor_path": ["next"],
            "pg_param": ["c"],
        },
    )
    stream = draft.current()
    assert stream["request"]["method"] == "POST" and stream["paginate"] == {
        "type": "cursor",
        "cursor_path": "next",
        "param": "c",
    }
    d.apply(draft, "request", {"method": ["GET"], "path": ["/q"], "paginate_type": ["none"]})
    assert "paginate" not in stream and "method" not in stream["request"]
    d.apply(draft, "keys", {"primary_key": [""], "load": ["full"], "grain": ["hour"]})
    assert "primary_key" not in stream and stream["full_refresh"] == {"grain": "hour"}
    d.apply(
        draft,
        "integrity",
        {
            "chk_volume_collapse": ["on"],
            "chk_volume_collapse_value": ["0.5"],
            "chk_volume_collapse_action": ["fail"],
        },
    )
    assert (
        stream["integrity"] == {"volume_collapse": {"action": "fail", "min_ratio": 0.5}}
        and "pii" not in stream
    )
    d.apply(draft, "schedule", {"schedule_kind": ["custom"], "cron": ["5 4 * * *"]})
    assert draft.schedule == "5 4 * * *"
    d.apply(draft, "schedule", {"schedule_kind": ["none"]})
    assert draft.schedule == ""
    d.apply(draft, "review", {"yaml": ["- not a mapping"]})
    assert draft.yaml_error == "the spec must be a mapping"


# ---------------------------------------------------------------- existing sources and settings


def test_source_editor_validates_previews_and_saves_with_comments(project: Path) -> None:
    c = client(project)
    file = project / "sources" / "demo.yaml"
    r = c.post("/sources/demo", data={"yaml": SOURCE, "action": "validate"}, headers=HX)
    assert "✔ Valid" in r.text
    r = c.post("/sources/demo", data={"yaml": "streams: [", "action": "validate"}, headers=HX)
    assert "Not valid" in r.text
    r = c.post("/sources/demo", data={"yaml": SOURCE, "action": "preview", "stream": "users"}, headers=HX)
    assert "5 record(s)" in r.text
    r = c.post("/sources/demo", data={"yaml": SOURCE, "action": "doctor", "stream": "users"}, headers=HX)
    assert "Doctor" in r.text
    broken = SOURCE.replace("page_number", "warp")
    r = c.post("/sources/demo", data={"yaml": broken, "action": "save"}, headers=HX)
    assert "Not saved" in r.text and file.read_text(encoding="utf-8") == SOURCE
    edited = SOURCE.replace("# source comment", "# edited in the UI")
    r = c.post("/sources/demo", data={"yaml": edited, "action": "save"}, headers=HX)
    assert "✔ Saved" in r.text and "# edited in the UI" in file.read_text(encoding="utf-8")


def test_settings_round_trip_keeps_comments_and_targets_the_profile(project: Path) -> None:
    c = client(project)
    file = project / "due_project.yaml"
    r = c.post(
        "/settings",
        data={"action": "destination", "url": "file://./lake", "format": "csv", "compression": "none"},
        headers=HX,
    )
    assert "Saved (comments kept)" in r.text
    text = file.read_text(encoding="utf-8")
    assert "# hand-written comment" in text and "# profile comment" in text
    assert load_project(project, env={}).sources["demo"].streams["users"].spec.destination.format == "csv"
    r = c.post(
        "/settings", data={"action": "pii", "default_action": "mask", "detect": ["email", "ip"]}, headers=HX
    )
    assert load_project(project, env={}).project.pii.detect == ["email", "ip"]
    before = file.read_text(encoding="utf-8")
    r = c.post(
        "/settings", data={"action": "yaml", "yaml": "spec_version: 1\nname: t\nwarp: 9\n"}, headers=HX
    )
    assert "Not saved" in r.text and file.read_text(encoding="utf-8") == before
    assert set_values("a: 1  # keep\n", {("b", "c"): 2, ("a",): None}).strip() == "b:\n  c: 2"
    assert save_validated(project, project / "new.yaml", "x: 1\n", None)[0]


def test_test_alert_goes_to_one_channel(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []

    def handler(r: httpx.Request) -> httpx.Response:
        sent.append(str(r.url))
        return httpx.Response(200)

    monkeypatch.setenv("HOOK_URL", "https://hooks.test/alert")
    c = client(project, httpx.MockTransport(handler))
    r = c.post("/settings", data={"action": "test_alert", "channel": "hook"}, headers=HX)
    assert "test alert sent to &#39;hook&#39;" in r.text and sent == ["https://hooks.test/alert"]
    r = c.post("/settings", data={"action": "test_alert", "channel": "nope"}, headers=HX)
    assert "no alert channel named" in r.text


# ---------------------------------------------------------------- runs, live events, schedules


def test_live_run_streams_progress_and_lists_the_run(project: Path) -> None:
    c = client(project)
    r = c.post("/sources/demo/run", headers=HX)
    job_id = r.headers["hx-redirect"].rsplit("/", 1)[1]
    body = wait_job(c, job_id)
    run_id = body["summary"]["run_id"]
    stream = c.get(f"/jobs/{job_id}/events").text
    events = [
        json.loads(line[len("data: ") :])["event"]
        for line in stream.splitlines()
        if line.startswith("data: ")
    ]
    assert events[0] == "run.started" and events[-1] == "job.done"
    assert {"unit.started", "page", "unit.finished", "run.finished"} <= set(events)
    assert c.get(f"/jobs/{job_id}").status_code == 200
    assert run_id in c.get("/runs").text and run_id in c.get("/").text
    detail = c.get(f"/runs/{run_id}")
    assert "committed" in detail.text
    report = c.get(f"/runs/{run_id}/report")
    assert report.status_code == 200 and report.headers["content-security-policy"].startswith(
        "default-src 'none'"
    )
    assert c.get("/jobs/nope").status_code == 404 and c.get("/jobs/nope/events").status_code == 404


def test_failed_run_can_be_retried(project: Path) -> None:
    calls = {"n": 0}

    def flaky(r: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(404, json={}) if calls["n"] == 1 else api(r)

    c = client(project, httpx.MockTransport(flaky))
    job = c.post("/run", headers=HX).headers["hx-redirect"].rsplit("/", 1)[1]
    first = wait_job(c, job)["summary"]
    assert first["exit_code"] == 1
    assert "Retry failed" in c.get(f"/runs/{first['run_id']}").text
    retry = c.post(f"/runs/{first['run_id']}/retry", headers=HX).headers["hx-redirect"].rsplit("/", 1)[1]
    assert wait_job(c, retry)["summary"]["exit_code"] == 0


def test_schedules_page_uses_the_schedule_module(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        devx_schedule,
        "list_entries",
        lambda project, **kw: [devx_schedule.Entry("demo", "0 6 * * *", "due run demo")],
    )
    monkeypatch.setattr(devx_schedule, "add", lambda *a, **kw: calls.append(("add", *a)) or "registered")
    monkeypatch.setattr(devx_schedule, "remove", lambda *a, **kw: calls.append(("remove", *a)) or True)
    c = client(project)
    assert "due run demo" in c.get("/schedules").text
    r = c.post("/schedules", data={"action": "add", "target": "demo", "schedule_kind": "hourly"}, headers=HX)
    assert "✔ Scheduled" in r.text, lis(r.text)
    assert calls[0][1:4] == ("uitest", project.resolve(), "demo") and calls[0][4] == "0 * * * *"
    r = c.post(
        "/schedules",
        data={"action": "add", "target": "all", "schedule_kind": "custom", "cron": "bad"},
        headers=HX,
    )
    assert "Scheduling failed" in r.text
    r = c.post("/schedules", data={"action": "remove", "target": "demo"}, headers=HX)
    assert "Removed" in r.text and calls[-1] == ("remove", "uitest", "demo")


def test_runner_progress_callback(project: Path) -> None:
    seen: list[dict[str, Any]] = []
    result = asyncio.run(
        run_project(
            load_project(project, env={}), env={}, transport=httpx.MockTransport(api), progress=seen.append
        )
    )
    assert result.exit_code == 0
    kinds = [e["event"] for e in seen]
    assert kinds[0] == "run.started" and kinds[-1] == "run.finished"
    pages = [e for e in seen if e["event"] == "page"]
    assert [p["records"] for p in pages] == [2, 4, 5]
    assert seen[-2]["event"] == "unit.finished" and seen[-2]["status"] == "committed"


# ---------------------------------------------------------------- JSON API and CLI


def test_json_api(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    c = client(project)
    info = c.get("/api/project").json()
    assert info["name"] == "uitest" and info["sources"]["demo"]["streams"] == ["users"]
    assert "source comment" in c.get("/api/sources/demo").json()["yaml"]
    assert c.get("/api/sources/zzz").status_code == 404
    bad = c.put("/api/sources/demo", json={"yaml": SOURCE.replace("page_number", "warp")}, headers=ORIGIN)
    assert bad.status_code == 422 and bad.json()["ok"] is False
    assert c.put("/api/sources/demo", json={"yaml": SOURCE}, headers=ORIGIN).json()["ok"] is True
    probe = c.post(
        "/api/probe", json={"mode": "url", "text": "https://api.test/users?page=1"}, headers=ORIGIN
    ).json()
    assert probe["ok"] and probe["spec"]["streams"]["users"]["records"] == "users"
    prev = c.post("/api/preview", json={"stream": "demo.users", "limit": 3}, headers=ORIGIN).json()
    assert len(prev["records"]) == 3
    assert c.post("/api/preview", json={"stream": "nodot"}, headers=ORIGIN).status_code == 400
    assert c.post("/api/doctor", json={"stream": "demo.users"}, headers=ORIGIN).json()["ok"]
    planned = c.post("/api/plan", json={}, headers=ORIGIN).json()
    assert planned["totals"]["units"] == 1
    job = c.post("/api/runs", json={"selection": ["demo"]}, headers=ORIGIN)
    assert job.status_code == 202
    assert wait_job(c, job.json()["job"])["summary"]["exit_code"] == 0
    assert len(c.get("/api/runs").json()["runs"]) == 1
    assert c.post("/api/runs", content=b"[1]", headers=ORIGIN).status_code == 400
    monkeypatch.setattr(devx_schedule, "list_entries", lambda project, **kw: [])
    assert c.get("/api/schedules").json() == {"ok": True, "entries": []}
    assert c.post("/api/schedules", json={"cron": "nope"}, headers=ORIGIN).status_code == 400
    stored: dict[str, str] = {}
    fake = types.ModuleType("keyring")
    fake.set_password = lambda service, name, value: stored.__setitem__(name, value)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "keyring", fake)
    ref = c.post("/api/secrets", json={"name": "TOKEN", "value": "v"}, headers=ORIGIN).json()
    assert ref == {"ok": True, "reference": "${keyring:due/TOKEN}"} and stored == {"TOKEN": "v"}
    assert c.post("/api/secrets", json={"name": "TOKEN"}, headers=ORIGIN).status_code == 400


def test_cli_ui_binds_loopback_only(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from due.cli.main import app

    started: dict[str, Any] = {}
    monkeypatch.setattr("uvicorn.run", lambda application, **kw: started.update(kw))
    monkeypatch.setattr("webbrowser.open", lambda url: started.setdefault("opened", url))
    runner = CliRunner()
    bad = runner.invoke(app, ["ui", "-C", str(project), "--host", "0.0.0.0", "--no-browser"])
    assert bad.exit_code != 0 and "loopback only" in str(bad.exception)
    ok = runner.invoke(app, ["ui", "-C", str(project), "--port", "9876", "--no-browser"])
    assert ok.exit_code == 0, ok.output
    assert started == {"host": "127.0.0.1", "port": 9876, "log_level": "warning"}
    assert re.search(r"http://127\.0\.0\.1:9876/\?token=[\w-]{20,}", ok.output)
    runner.invoke(app, ["ui", "-C", str(project)])
    assert started["opened"].startswith("http://127.0.0.1:8765/?token=")
