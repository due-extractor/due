"""M7: init (URL/curl/HAR/Postman/OpenAPI), analysis, doctor, discover, plan, test record/replay,
query, diff and schedule. Network is mocked; the live checks run in the real-API session."""

from __future__ import annotations

import asyncio
import base64
import json
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from typer.testing import CliRunner

from due.devx import analyze, cassette, schedule
from due.devx import init as drafting
from due.devx.diff import diff_runs
from due.devx.inspect import discover, doctor
from due.devx.plan import plan, totals
from due.devx.query import run_query
from due.errors import ConfigError
from due.http import FakeClock
from due.run.runner import run_project
from due.spec.loader import load_project
from tests.unit.test_m4 import T0, project_yaml, source

ITEMS = [
    {"id": i, "name": f"n{i}", "updated_at": f"2026-11-2{i % 8}T10:00:00Z", "mail": f"u{i}@ex.com"}
    for i in range(1, 6)
]


def paged_api(r: httpx.Request) -> httpx.Response:
    page = int(r.url.params.get("page", 1))
    body = {"items": ITEMS[(page - 1) * 2 : page * 2], "total": len(ITEMS)}
    return httpx.Response(
        200, json=body, headers={"X-RateLimit-Remaining": "4900", "X-RateLimit-Limit": "5000"}
    )


# ---------------------------------------------------------------- analysis


def test_analysis_finds_records_keys_cursors_pii_and_paging() -> None:
    assert analyze.find_records([{"a": 1}]) == ("$", [{"a": 1}])
    assert analyze.find_records({"data": [{"a": 1}]})[0] == "data"
    assert analyze.find_records({"meta": {}, "payload": {"rows": [{"a": 1}, {"a": 2}]}})[0] == "payload.rows"
    stats = analyze.field_stats(ITEMS)
    assert analyze.suggest_primary_key(stats) == "id"
    assert analyze.suggest_cursor(stats) == ("updated_at", "iso8601")
    assert analyze.suggest_pii(stats, ("email",)) == {"mail": "email"}
    assert analyze.cursor_kind([1764307375, 1764307999]) == "epoch"
    assert analyze.cursor_kind([1764307375000]) == "epoch_ms" and analyze.cursor_kind([3, 4]) is None
    link = analyze.suggest_pagination({}, {"Link": '<https://x/y?page=2>; rel="next"'}, {}, 10)
    assert link.paginate == {"type": "link_header"}
    nxt = analyze.suggest_pagination({"next": "https://x/y?p=2", "results": []}, {}, {}, 10)
    assert nxt.paginate == {"type": "next_url", "next_path": "next"}
    cur = analyze.suggest_pagination({"meta": {"next_cursor": "abc"}}, {}, {}, 10)
    assert cur.paginate == {"type": "cursor", "cursor_path": "meta.next_cursor", "param": "cursor"}
    page = analyze.suggest_pagination({"info": {"pages": 9}}, {}, {"page": 1, "per_page": 20}, 20)
    assert page.paginate == {
        "type": "page_number",
        "param": "page",
        "start": 1,
        "size_param": "per_page",
        "size": 20,
        "total_pages_path": "info.pages",
    }
    off = analyze.suggest_pagination({"total": 99}, {}, {"skip": 0, "limit": 30}, 30)
    assert off.paginate == {
        "type": "offset_limit",
        "offset_param": "skip",
        "limit_param": "limit",
        "limit": 30,
        "total_path": "total",
    }
    assert analyze.suggest_pagination({"x": 1}, {}, {}, 3).paginate is None
    assert (
        analyze.safe_name("Rick & Morty API!", "api") == "rick_morty_api"
        and analyze.safe_name("123", "s") == "s_123"
    )


# ---------------------------------------------------------------- init


def test_init_from_url_probes_and_writes_a_valid_project(tmp_path: Path) -> None:
    draft = drafting.from_url(
        "https://api.example.com/v1/items?page=1&api_key=SECRET123",
        detectors=("email",),
        transport=httpx.MockTransport(paged_api),
    )
    assert draft.name == "example" and draft.auth == {
        "type": "api_key",
        "in": "query",
        "name": "api_key",
        "value": "${EXAMPLE_API_KEY}",
    }
    stream = draft.streams[0]
    assert (stream.name, stream.records, stream.primary_key, stream.cursor) == (
        "items",
        "items",
        "id",
        ("updated_at", "iso8601"),
    )
    assert stream.paginate == {"type": "page_number", "param": "page", "start": 1} and stream.pii == {
        "mail": "email"
    }
    path, created = drafting.write_draft(draft, tmp_path)
    text = path.read_text(encoding="utf-8")
    assert created and "SECRET123" not in text and "${EXAMPLE_API_KEY}" in text and "# pii:" in text
    project = load_project(tmp_path)  # the draft validates
    assert "items" in project.sources["example"].streams
    with pytest.raises(ConfigError, match="already exists"):
        drafting.write_draft(draft, tmp_path)


def test_init_from_curl_turns_credentials_into_placeholders() -> None:
    cmd = (
        "curl -X POST 'https://api.acme.io/search?q=x' -H 'Authorization: Bearer tok-abc' "
        "-H 'X-Team: data' -H 'Accept: application/json' --data-raw '{\"size\": 10}' --compressed"
    )
    method, url, _, body, user = drafting.parse_curl(cmd)
    assert (method, url, body, user) == ("POST", "https://api.acme.io/search?q=x", {"size": 10}, None)
    draft = drafting.from_curl(cmd, probe=False)
    assert draft.auth == {"type": "bearer", "token": "${ACME_TOKEN}"} and draft.headers == {"X-Team": "data"}
    assert draft.probe_secrets == {"ACME_TOKEN": "tok-abc"} and "tok-abc" not in drafting.render(draft)
    basic = drafting.from_curl("curl -u bob:pw https://h.test/x", probe=False)
    assert basic.auth == {"type": "basic", "username": "bob", "password": "${H_PASSWORD}"}
    seen: list[httpx.Request] = []

    def api(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        return httpx.Response(401)

    probed = drafting.from_curl(
        "curl https://api.acme.io/x -H 'Authorization: Bearer real'", transport=httpx.MockTransport(api)
    )
    assert seen[0].headers["Authorization"] == "Bearer real"  # the real value is used only in memory
    assert "needs credentials" in probed.streams[0].notes[0]
    with pytest.raises(ConfigError, match="no URL"):
        drafting.parse_curl("curl -H 'A: b'")


def test_init_from_har_uses_recorded_responses(tmp_path: Path) -> None:
    def entry(url: str, body: Any, mime: str = "application/json", status: int = 200) -> dict[str, Any]:
        text = json.dumps(body)
        return {
            "request": {
                "method": "GET",
                "url": url,
                "headers": [
                    {"name": "X-Api-Key", "value": "k-1"},
                    {"name": "Accept-Language", "value": "en"},
                ],
            },
            "response": {
                "status": status,
                "headers": [],
                "content": {
                    "mimeType": mime,
                    "text": base64.b64encode(text.encode()).decode(),
                    "encoding": "base64",
                },
            },
        }

    har = {"log": {"entries": [
        entry("https://shop.test/api/orders?page=1", {"data": ITEMS}),
        entry("https://shop.test/api/orders?page=2", {"data": ITEMS}),  # same path: one stream
        entry("https://shop.test/logo.png", {}, mime="image/png"),
        entry("https://cdn.other.test/api/x", [{"id": 1}]),
    ]}}  # fmt: skip
    path = tmp_path / "s.har"
    path.write_text(json.dumps(har), encoding="utf-8")
    draft = drafting.from_har(path, detectors=("email",))
    assert draft.name == "shop" and [s.name for s in draft.streams] == ["orders"]
    assert draft.auth == {"type": "api_key", "in": "header", "name": "X-Api-Key", "value": "${SHOP_API_KEY}"}
    assert draft.streams[0].records == "data" and draft.streams[0].primary_key == "id"
    assert any("other hosts" in n for n in draft.notes)
    empty = tmp_path / "e.har"
    empty.write_text(json.dumps({"log": {"entries": []}}), encoding="utf-8")
    with pytest.raises(ConfigError, match="no JSON API calls"):
        drafting.from_har(empty)


def test_init_from_postman_collection(tmp_path: Path) -> None:
    collection = {
        "info": {"name": "Billing API"},
        "variable": [{"key": "baseUrl", "value": "https://billing.test"}, {"key": "apiToken", "value": "sekrit"}],
        "auth": {"type": "bearer", "bearer": [{"key": "token", "value": "{{apiToken}}"}]},
        "item": [
            {"name": "Invoices", "item": [
                {"name": "List invoices", "request": {"method": "GET", "url": {"raw": "{{baseUrl}}/v2/invoices?limit=50"}}},
                {"name": "Search", "request": {"method": "POST", "url": "{{baseUrl}}/v2/invoices/search",
                                               "body": {"mode": "raw", "raw": "{\"status\": \"open\"}"}}},
            ]},
            {"name": "Elsewhere", "request": {"method": "GET", "url": "https://other.test/x"}},
        ],
    }  # fmt: skip
    path = tmp_path / "c.json"
    path.write_text(json.dumps(collection), encoding="utf-8")
    draft = drafting.from_postman(path)
    assert draft.name == "billing_api" and draft.base_url == "https://billing.test"
    assert draft.auth == {"type": "bearer", "token": "${BILLING_API_APITOKEN}"}
    assert [(s.name, s.method, s.path, s.params, s.body) for s in draft.streams] == [
        ("invoices", "GET", "/v2/invoices", {"limit": 50}, None),
        ("post_search", "POST", "/v2/invoices/search", {}, {"status": "open"}),
    ]
    assert "sekrit" not in drafting.render(draft) and any("another host" in n for n in draft.notes)


def test_init_from_openapi(tmp_path: Path) -> None:
    doc = {
        "openapi": "3.0.3",
        "info": {"title": "Pet Store"},
        "servers": [{"url": "https://pets.test/v1"}],
        "components": {
            "securitySchemes": {"key": {"type": "apiKey", "in": "header", "name": "X-API-Key"}},
            "schemas": {"Pet": {"type": "object", "properties": {"id": {"type": "integer"}, "updated_at": {"type": "string", "format": "date-time"}}}},
        },
        "paths": {
            "/pets": {"get": {"operationId": "listPets", "summary": "List pets",
                              "parameters": [{"name": "page", "in": "query"}, {"name": "per_page", "in": "query"}],
                              "responses": {"200": {"content": {"application/json": {"schema": {"type": "object", "properties": {
                                  "data": {"type": "array", "items": {"$ref": "#/components/schemas/Pet"}}}}}}}}}},
            "/pets/{id}": {"get": {"parameters": [{"name": "id", "in": "path", "required": True}], "responses": {"200": {}}}},
            "/health": {"get": {"responses": {"200": {"content": {"application/json": {"schema": {"type": "object"}}}}}}},
        },
    }  # fmt: skip
    path = tmp_path / "openapi.yaml"
    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    draft = drafting.from_openapi(str(path))
    assert draft.name == "pet_store" and draft.base_url == "https://pets.test/v1"
    assert draft.auth == {
        "type": "api_key",
        "in": "header",
        "name": "X-API-Key",
        "value": "${PET_STORE_API_KEY}",
    }
    (s,) = draft.streams
    assert (s.name, s.records, s.primary_key, s.cursor) == (
        "listpets",
        "data",
        "id",
        ("updated_at", "iso8601"),
    )
    assert s.paginate == {
        "type": "page_number",
        "param": "page",
        "start": 1,
        "size_param": "per_page",
        "size": 100,
    }
    assert any("path parameters were skipped" in n for n in draft.notes)
    drafting.write_draft(draft, tmp_path / "proj")
    load_project(tmp_path / "proj")
    with pytest.raises(ConfigError, match="not an OpenAPI"):
        bad = tmp_path / "x.yaml"
        bad.write_text("a: 1", encoding="utf-8")
        drafting.from_openapi(str(bad))


def test_init_cli_creates_project_and_drafts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from due.cli.main import app

    cli = CliRunner()
    made = cli.invoke(app, ["init", str(tmp_path / "p")])
    assert made.exit_code == 0 and (tmp_path / "p" / "due_project.yaml").exists()
    real = drafting.from_url

    def fake(url: str, **kw: Any) -> Any:
        return real(url, **{**kw, "transport": httpx.MockTransport(paged_api)})

    monkeypatch.setattr(drafting, "from_url", fake)
    drafted = cli.invoke(
        app, ["init", str(tmp_path / "p"), "--from-url", "https://api.example.com/items?page=1"]
    )
    assert drafted.exit_code == 0, drafted.stdout
    assert "passes `due validate`" in drafted.stdout and "example.items" in drafted.stdout
    both = cli.invoke(app, ["init", "--from-url", "x", "--from-curl", "y"])
    assert both.exit_code != 0


# ---------------------------------------------------------------- doctor / discover / plan


def _paged_project(make_project: Any, extra: str = "") -> Path:
    body = ("request: { path: /items }\nrecords: items\nprimary_key: id\n"
            "paginate: { type: page_number, param: page, start: 1, size: 2 }" + extra)  # fmt: skip
    root: Path = make_project(project_yaml(), {"demo.yaml": source(body)})
    return root


def test_doctor_reports_each_check(make_project: Any) -> None:
    root = _paged_project(make_project)
    _, checks = asyncio.run(
        doctor(load_project(root, env={}), "demo.items", env={}, transport=httpx.MockTransport(paged_api))
    )
    results = {c.name: c.status for c in checks}
    assert results == {"auth": "pass", "records": "pass", "primary key": "pass", "pagination": "pass",
                       "page overlap": "pass", "stable order": "pass", "rate limit": "pass"}  # fmt: skip
    assert "4,900 of 5,000" in next(c.detail for c in checks if c.name == "rate limit")

    first_pages = iter(range(100))

    def unstable(r: httpx.Request) -> httpx.Response:
        if r.url.params.get("page") == "1":  # the same request returns a different order each time
            rows = [{"id": 1}, {"id": 2}] if next(first_pages) % 2 == 0 else [{"id": 2}, {"id": 1}]
            return httpx.Response(200, json={"items": rows})
        return httpx.Response(200, json={"items": [{"id": 2}]})  # repeats a key from page 1

    _, checks = asyncio.run(
        doctor(load_project(root, env={}), "demo.items", env={}, transport=httpx.MockTransport(unstable))
    )
    statuses = {c.name: c.status for c in checks}
    assert statuses["page overlap"] == "warn" and statuses["stable order"] == "warn"
    denied = asyncio.run(
        doctor(
            load_project(root, env={}),
            "demo.items",
            env={},
            transport=httpx.MockTransport(lambda r: httpx.Response(401)),
        )
    )[1]
    assert denied[0].name == "auth" and denied[0].status == "fail"


def test_discover_suggests_from_a_sample(make_project: Any) -> None:
    root = _paged_project(make_project)
    d = asyncio.run(
        discover(load_project(root, env={}), "demo.items", env={}, transport=httpx.MockTransport(paged_api))
    )
    assert len(d.sample.records) == 5 and d.primary_key == "id" and d.cursor == ("updated_at", "iso8601")
    assert d.pii == {"mail": "email"} and set(d.stats) == {"id", "name", "updated_at", "mail"}


def test_plan_estimates_from_history(make_project: Any) -> None:
    root = _paged_project(make_project, "\nfull_refresh: { grain: run }")
    project = load_project(root, env={})
    _, rows = asyncio.run(plan(project, env={}))
    assert rows[0].status == "planned" and rows[0].requests is None and totals(rows)["unknown"] == 1
    asyncio.run(
        run_project(project, env={}, transport=httpx.MockTransport(paged_api), clock=FakeClock(), now=T0)
    )
    _, rows = asyncio.run(plan(load_project(root, env={}), env={}))
    assert rows[0].requests == 3 and rows[0].basis == "pages of the last committed run"


# ---------------------------------------------------------------- test record / replay


def test_cassette_records_redacts_and_replays(make_project: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    body = ("request: { path: /items, params: { token: '${DEMO_TOKEN}' } }\nrecords: items\nprimary_key: id\n"
            "paginate: { type: page_number, param: page, start: 1, size: 2 }")  # fmt: skip
    root: Path = make_project(project_yaml(), {"demo.yaml": source(body)})
    project = load_project(root, env={"DEMO_TOKEN": "tok-SECRET"})

    def api(r: httpx.Request) -> httpx.Response:
        response = paged_api(r)
        return httpx.Response(
            200, json={**response.json(), "echo": str(r.url)}, headers={"Set-Cookie": "sid=abc"}
        )

    path, data = asyncio.run(
        cassette.record(
            project, "demo.items", pages=5, env={"DEMO_TOKEN": "tok-SECRET"}, inner=httpx.MockTransport(api)
        )
    )
    raw = path.read_text(encoding="utf-8")
    assert "tok-SECRET" not in raw and "sid=abc" not in raw and "<redacted>" in raw
    assert (
        data["expect"]["records"] == 5 and data["expect"]["pages"] == 3 and data["expect"]["first_key"] == "1"
    )
    monkeypatch.delenv("DEMO_TOKEN", raising=False)  # CI: no credentials
    ok = asyncio.run(cassette.replay(load_project(root, env={}), "demo.items"))
    assert ok.passed, ok.differences
    data["expect"]["records"] = 6
    path.write_text(json.dumps(data), encoding="utf-8")
    bad = asyncio.run(cassette.replay(load_project(root, env={}), "demo.items"))
    assert not bad.passed and bad.differences == ["records: expected 6, got 5"]
    assert cassette.all_cassettes(load_project(root, env={})) == ["demo.items"]
    with pytest.raises(ConfigError, match="no cassette"):
        asyncio.run(cassette.replay(load_project(root, env={}), "demo.other"))


def test_recorder_records_a_followed_redirect() -> None:
    # a GET that gets a 303 stays a GET, and httpx sends it on with the original, unread body stream
    # (a report poll that redirects to its results); recording it must not crash
    def api(r: httpx.Request) -> httpx.Response:
        if r.url.path == "/status":
            return httpx.Response(303, headers={"location": "/results"}, json={"jobStatus": "FINISHED"})
        return httpx.Response(200, json={"results": [1]})

    class Network(httpx.AsyncBaseTransport):  # like the real transport: streams the body, never reads it
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            return api(request)

    async def go() -> tuple[httpx.Response, cassette.Recorder]:
        recorder = cassette.Recorder(Network())
        async with httpx.AsyncClient(transport=recorder, follow_redirects=True) as client:
            return await client.get("https://api.test/status"), recorder

    response, recorder = asyncio.run(go())
    assert response.json() == {"results": [1]}
    assert [
        (i["request"]["method"], i["request"]["url"], i["response"]["status"]) for i in recorder.interactions
    ] == [
        ("GET", "https://api.test/status", 303),
        ("GET", "https://api.test/results", 200),
    ]


# ---------------------------------------------------------------- query / diff


def test_query_and_diff_over_the_lake(make_project: Any) -> None:
    body = ("request: { path: /x }\nprimary_key: id\n"
            "incremental: { cursor_field: t, param: since, start: '2026-11-28T00:00:00Z', lookback: 0s, safety_lag: 0s }")  # fmt: skip
    root: Path = make_project(project_yaml(), {"demo.yaml": source(body)})
    project = load_project(root, env={})
    clock = FakeClock()

    def go(rows: list[dict[str, Any]], at: Any, windows: Any = None) -> Any:
        api = httpx.MockTransport(lambda r: httpx.Response(200, json=rows))
        return asyncio.run(
            run_project(
                load_project(root, env={}), env={}, transport=api, clock=clock, now=at, windows=windows
            )
        )

    from datetime import timedelta

    first = go(
        [{"id": 1, "t": "2026-11-28T01:00:00Z", "v": "a"}, {"id": 2, "t": "2026-11-28T02:00:00Z", "v": "b"}],
        T0,
    )
    second = go(
        [{"id": 1, "t": "2026-11-28T07:00:00Z", "v": "a2"}, {"id": 3, "t": "2026-11-28T07:30:00Z", "v": "c"}],
        T0 + timedelta(hours=2),
    )
    result = run_query(project, "SELECT count(*) FROM demo__items")
    assert result.rows == [(4,)] and "demo__items__latest" in result.views
    latest = run_query(project, "SELECT id, v FROM demo__items__latest ORDER BY id")
    assert latest.rows == [(1, "a2"), (2, "b"), (3, "c")]
    aliased = run_query(project, "SELECT count(*) FROM demo__items", latest=True)
    assert aliased.rows == [(3,)]
    with pytest.raises(ConfigError, match="query failed"):
        run_query(project, "SELECT * FROM nope")
    (d,) = diff_runs(project, first.run_id, second.run_id)
    assert (d.added, d.removed, d.changed) == (["3"], ["2"], ["1"])  # by key; 1 is a changed version
    from datetime import datetime

    from due.sources.window import Window

    u = second.units[0]  # redo exactly that window (as `due backfill` would): the old attempt goes to trash
    again = {
        ("demo", "items"): [
            Window(datetime.fromisoformat(u.window_start), datetime.fromisoformat(u.window_end), "explicit")
        ]
    }
    rerun = go([{"id": 3, "t": "2026-11-28T07:30:00Z", "v": "c2"}], T0 + timedelta(hours=2), again)
    (same,) = diff_runs(load_project(root, env={}), second.run_id, rerun.run_id)
    assert (
        same.window_a == same.window_b and same.changed == ["3"] and same.removed == ["1"]
    )  # reads the trash
    with pytest.raises(ConfigError, match="no run summary"):
        diff_runs(project, "NOPE", second.run_id)


# ---------------------------------------------------------------- schedule


class FakeShell:
    def __init__(self) -> None:
        self.crontab = "MAILTO=me\n0 1 * * * other-job\n"
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        if args[:2] == ["crontab", "-l"]:
            return subprocess.CompletedProcess(args, 0, self.crontab, "")
        if args[:2] == ["crontab", "-"]:
            self.crontab = kw["input"]
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[:2] == ["schtasks", "/Query"]:
            out = ('"HostName","TaskName","Next Run Time","Status","Schedule Type","Task To Run"\n'
                   '"pc","\\DUE\\proj\\github","x","Ready","Daily","due run github"\n'
                   '"pc","\\Other\\task","x","Ready","Daily","x"\n')  # fmt: skip
            return subprocess.CompletedProcess(args, 0, out, "")
        return subprocess.CompletedProcess(args, 0, "", "")


def test_cron_add_list_remove_keeps_other_entries(tmp_path: Path) -> None:
    shell = FakeShell()
    line = schedule.add("proj", tmp_path, "github.issues", "15 6 * * *", "prod", run=shell, windows=False)
    assert (
        line.startswith("15 6 * * * ") and "run github.issues --project" in line and "--profile prod" in line
    )
    schedule.add(
        "proj", tmp_path, "github.issues", "30 7 * * *", None, run=shell, windows=False
    )  # replaces its block
    assert shell.crontab.count("# >>> due:proj:github.issues") == 1 and "other-job" in shell.crontab
    (entry,) = schedule.list_entries("proj", run=shell, windows=False)
    assert entry.target == "github.issues" and entry.schedule == "30 7 * * *"
    assert schedule.remove("proj", "github.issues", run=shell, windows=False)
    assert "due:proj" not in shell.crontab and "other-job" in shell.crontab
    assert not schedule.remove("proj", "github.issues", run=shell, windows=False)
    with pytest.raises(ConfigError, match="5 fields"):
        schedule.add("proj", tmp_path, "x", "* *", None, run=shell, windows=False)


def test_windows_task_scheduler_translation(tmp_path: Path) -> None:
    assert schedule.schtasks_schedule("*/15 * * * *") == ["/SC", "MINUTE", "/MO", "15"]
    assert schedule.schtasks_schedule("5 * * * *") == ["/SC", "HOURLY", "/ST", "00:05"]
    assert schedule.schtasks_schedule("0 */6 * * *") == ["/SC", "HOURLY", "/MO", "6", "/ST", "00:00"]
    assert schedule.schtasks_schedule("15 6 * * *") == ["/SC", "DAILY", "/ST", "06:15"]
    assert schedule.schtasks_schedule("0 9 * * 1,5") == ["/SC", "WEEKLY", "/D", "MON,FRI", "/ST", "09:00"]
    assert schedule.schtasks_schedule("0 3 1 * *") == ["/SC", "MONTHLY", "/D", "1", "/ST", "03:00"]
    for bad in ("0 3 * 6 *", "0 3-5 * * *"):
        with pytest.raises(ConfigError):
            schedule.schtasks_schedule(bad)
    shell = FakeShell()
    schedule.add("proj", tmp_path, "github", "15 6 * * *", None, run=shell, windows=True)
    create = shell.calls[-1]
    assert create[:5] == ["schtasks", "/Create", "/F", "/TN", "DUE\\proj\\github"] and "/SC" in create
    (entry,) = schedule.list_entries("proj", run=shell, windows=True)
    assert entry.target == "github" and entry.schedule == "Daily"
    assert schedule.remove("proj", "github", run=shell, windows=True)


@pytest.mark.parametrize("kind", ["github-actions", "airflow", "cloud-scheduler", "eventbridge"])
def test_schedule_export_templates(kind: str) -> None:
    name, text = schedule.export(
        kind, project="demo", target="github.issues", expr="15 6 * * *", profile="prod"
    )
    assert (
        "due run github.issues --profile prod" in text.replace('", "', " ").replace('\\"', '"')
        or "github.issues" in text
    )
    if kind == "github-actions":
        doc = yaml.safe_load(text)
        triggers = doc.get("on", doc.get(True))  # YAML 1.1 reads the key `on` as true; GitHub doesn't
        assert triggers["schedule"][0]["cron"] == "15 6 * * *" and name.startswith(".github/workflows/")
    elif kind == "eventbridge":
        doc = json.loads(text)
        assert doc["ScheduleExpression"] == "cron(15 6 * * ? *)"
        assert json.loads(doc["Target"]["Input"])["containerOverrides"][0]["command"] == [
            "due",
            "run",
            "github.issues",
            "--profile",
            "prod",
        ]
    elif kind == "airflow":
        compile(text, name, "exec")
    else:
        assert text.startswith("#!/usr/bin/env bash") and "run.googleapis.com" in text
    with pytest.raises(ConfigError, match="unknown export"):
        schedule.export("cronjob", project="d", target="x", expr="0 0 * * *", profile=None)


def test_cli_dev_commands(make_project: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from due.cli import main as cli_main
    from due.cli.main import app

    root = _paged_project(make_project)
    monkeypatch.setattr(cli_main.out, "width", 220)
    import due.devx.inspect as inspect_mod

    real_sample = inspect_mod.sample

    async def fake_sample(project: Any, selection: str, max_pages: int, **kw: Any) -> Any:
        return await real_sample(
            project, selection, max_pages, **{**kw, "env": {}, "transport": httpx.MockTransport(paged_api)}
        )

    monkeypatch.setattr(inspect_mod, "sample", fake_sample)
    cli = CliRunner()
    doc = cli.invoke(app, ["doctor", "demo.items", "-C", str(root)])
    assert doc.exit_code == 0 and "stable order" in doc.stdout
    found = cli.invoke(app, ["discover", "demo.items", "-C", str(root)])
    assert found.exit_code == 0 and "primary_key: id" in found.stdout and "mail: hash" in found.stdout
    planned = cli.invoke(app, ["plan", "-C", str(root)])
    assert planned.exit_code == 0 and "without history" in planned.stdout
    exported = cli.invoke(
        app,
        [
            "schedule",
            "export",
            "all",
            "--to",
            "airflow",
            "--cron",
            "0 5 * * *",
            "-C",
            str(root),
            "-o",
            str(tmp_path / "dag.py"),
        ],
    )
    assert exported.exit_code == 0 and (tmp_path / "dag.py").exists()
    dry = cli.invoke(app, ["schedule", "add", "demo", "--cron", "15 6 * * *", "--dry-run", "-C", str(root)])
    assert dry.exit_code == 0 and "would register" in dry.stdout


def test_cli_test_query_and_diff(make_project: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    import due.devx.cassette as cassette_mod
    import due.run.runner as runner_mod
    from due.cli import main as cli_main
    from due.cli.main import app

    root = _paged_project(make_project, "\nfull_refresh: { grain: run }")
    monkeypatch.setattr(cli_main.out, "width", 220)
    real_record = cassette_mod.record

    async def fake_record(project: Any, selection: str, **kw: Any) -> Any:
        return await real_record(
            project, selection, **{**kw, "env": {}, "inner": httpx.MockTransport(paged_api)}
        )

    monkeypatch.setattr(cassette_mod, "record", fake_record)
    cli = CliRunner()
    recorded = cli.invoke(app, ["test", "record", "demo.items", "-C", str(root)])
    assert recorded.exit_code == 0, recorded.stdout
    assert "expect: 5 record(s), 3 page(s)" in recorded.stdout
    replayed = cli.invoke(app, ["test", "replay", "-C", str(root)])
    assert (
        replayed.exit_code == 0
        and "PASS demo.items" in replayed.stdout
        and "1 passed, 0 failed" in replayed.stdout
    )
    assert cli.invoke(app, ["test", "bogus", "-C", str(root)]).exit_code != 0

    real_run = runner_mod.run_project
    api = httpx.MockTransport(paged_api)

    async def fake_run(project: Any, selection: Any = None, **kw: Any) -> Any:
        return await real_run(project, selection, env={}, transport=api, **kw)

    monkeypatch.setattr(runner_mod, "run_project", fake_run)
    for _ in range(2):
        assert cli.invoke(app, ["run", "-C", str(root)]).exit_code == 0
    table = cli.invoke(
        app, ["query", "SELECT id, name FROM demo__items__latest ORDER BY id", "-C", str(root)]
    )
    assert table.exit_code == 0 and "n5" in table.stdout and "5 row(s)" in table.stdout
    as_csv = cli.invoke(
        app, ["query", "SELECT count(*) AS n FROM demo__items", "--format", "csv", "-C", str(root)]
    )
    assert as_csv.stdout.splitlines()[-2:] == ["n", "10"]  # two full-refresh windows, both current
    as_json = cli.invoke(app, ["query", "SELECT 1 AS one", "--format", "json", "-C", str(root)])
    assert json.loads(as_json.stdout.strip()) == {"one": 1}
    runs = sorted(p.stem for p in (root / "lake" / "_due" / "runs").glob("*.json"))
    diffed = cli.invoke(app, ["diff", runs[0], runs[1], "-C", str(root)])
    assert diffed.exit_code == 0 and "+0 -0 ~0 =5" in diffed.stdout
    as_json = cli.invoke(app, ["diff", runs[0], runs[1], "demo.items", "--json", "-C", str(root)])
    assert json.loads(as_json.stdout.strip())["unchanged"] == 5


def test_cassette_protects_pii_before_writing(make_project: Any) -> None:
    yaml_text = project_yaml().replace(
        "pii: { detect: [] }", "pii: { detect: [email], salt: '${S:-salt-for-tests}' }"
    )
    body = "request: { path: /items }\nrecords: items\nprimary_key: id\npaginate: { type: page_number, param: page, start: 1, size: 2 }"
    root: Path = make_project(yaml_text, {"demo.yaml": source(body)})
    project = load_project(root, env={})
    path, data = asyncio.run(
        cassette.record(project, "demo.items", pages=5, env={}, inner=httpx.MockTransport(paged_api))
    )
    raw = path.read_text(encoding="utf-8")
    assert (
        "@ex.com" not in raw and data["pii_protected_records"] == 5
    )  # emails hashed in the stored responses
    assert data["expect"]["records"] == 5 and data["expect"]["first_key"] == "1"
    assert asyncio.run(cassette.replay(load_project(root, env={}), "demo.items")).passed
