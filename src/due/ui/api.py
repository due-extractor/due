"""JSON API of `due ui` (LLD §9), for scripts and tests. Same engine calls as the HTML screens."""

from __future__ import annotations

import json
from dataclasses import asdict
from http import HTTPStatus
from typing import Any

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from due.devx import inspect as devx_inspect
from due.devx import plan as devx_plan
from due.devx import schedule as devx_schedule
from due.devx.analyze import safe_name
from due.errors import ConfigError, DueError, Issue
from due.preview import preview
from due.ui import drafts as d
from due.ui.pages import job_events, state_of
from due.ui.settings import save_validated
from due.ui.state import issues_text


def _error(exc: BaseException, status: int = HTTPStatus.BAD_REQUEST) -> JSONResponse:
    return JSONResponse({"ok": False, "errors": d.error_lines(exc)}, status_code=status)


async def _json(request: Request) -> dict[str, Any]:
    try:
        data = json.loads(await request.body() or b"{}")
    except ValueError as exc:
        raise ConfigError([Issue(f"request body is not JSON: {exc}")]) from exc
    if not isinstance(data, dict):
        raise ConfigError([Issue("request body must be a JSON object")])
    return data


async def project(request: Request) -> Response:
    ui = state_of(request)
    loaded, errors = ui.try_load()
    body: dict[str, Any] = {
        "root": str(ui.root),
        "name": ui.project_name(),
        "profile": ui.profile,
        "profiles": ui.profiles(),
        "exists": ui.has_project(),
        "errors": errors,
        "sources": {
            name: {
                "file": str(path),
                "streams": list(loaded.sources[name].streams) if loaded and name in loaded.sources else [],
            }
            for name, path in ui.source_files(loaded).items()
        },
    }
    return JSONResponse(body)


async def source_get(request: Request) -> Response:
    ui = state_of(request)
    loaded, _ = ui.try_load()
    path = ui.source_files(loaded).get(str(request.path_params["name"]))
    if path is None:
        return JSONResponse({"ok": False, "errors": ["no such source"]}, status_code=HTTPStatus.NOT_FOUND)
    return JSONResponse({"ok": True, "file": str(path), "yaml": path.read_text(encoding="utf-8")})


async def source_put(request: Request) -> Response:
    ui = state_of(request)
    name = str(request.path_params["name"])
    try:
        data = await _json(request)
    except ConfigError as exc:
        return _error(exc)
    text = str(data.get("yaml") or "")
    loaded, _ = ui.try_load()
    path = ui.source_files(loaded).get(name) or ui.root / "sources" / f"{safe_name(name, 'source')}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    ok, issues = save_validated(ui.root, path, text.rstrip() + "\n", ui.profile)
    status = HTTPStatus.OK if ok else HTTPStatus.UNPROCESSABLE_ENTITY
    return JSONResponse(
        {"ok": ok, "file": str(path), "errors": issues_text(list(issues))}, status_code=status
    )


def _selection(data: dict[str, Any]) -> str:
    selection = str(data.get("stream") or "")
    if "." not in selection:
        raise ConfigError([Issue("give 'stream' as 'source.stream'")])
    return selection


async def probe(request: Request) -> Response:
    """One request through `due init`'s importer: status, detected records, paging and suggestions."""
    ui = state_of(request)
    try:
        data = await _json(request)
        base, _ = d.base_project(ui.root, ui.profile)
        sd = await run_in_threadpool(
            d.connect, str(data.get("mode") or "url"), str(data.get("text") or ""), data.get("name"),
            d.detectors_of(base), ui.transport,
        )  # fmt: skip
    except (DueError, ValueError, OSError) as exc:
        return _error(exc)
    return JSONResponse(
        {
            "ok": True,
            "spec": d.spec_from_draft(sd),
            "notes": [*sd.notes, *(n for s in sd.streams for n in s.notes)],
        }
    )


async def preview_api(request: Request) -> Response:
    ui = state_of(request)
    try:
        data = await _json(request)
        limit = int(data.get("limit") or d.ui_settings()["preview_limit"])
        result = await preview(ui.load(), _selection(data), limit=limit, env=ui.env(), transport=ui.transport)
    except (DueError, ValueError) as exc:
        return _error(exc)
    body = {"ok": True, "records": result.records, "fields": result.fields, "requests": result.requests}
    return JSONResponse(json.loads(json.dumps(body, default=str)))


async def doctor_api(request: Request) -> Response:
    ui = state_of(request)
    try:
        data = await _json(request)
        _, checks = await devx_inspect.doctor(
            ui.load(), _selection(data), env=ui.env(), transport=ui.transport
        )
    except DueError as exc:
        return _error(exc)
    return JSONResponse(
        {"ok": not any(c.status == "fail" for c in checks), "checks": [asdict(c) for c in checks]}
    )


async def plan_api(request: Request) -> Response:
    ui = state_of(request)
    try:
        data = await _json(request)
        selection = data.get("selection") or None
        _, rows = await devx_plan.plan(ui.load(), selection, env=ui.env())
    except DueError as exc:
        return _error(exc)
    return JSONResponse({"ok": True, "units": [asdict(r) for r in rows], "totals": devx_plan.totals(rows)})


async def runs_get(request: Request) -> Response:
    ui = state_of(request)
    try:
        summaries = await run_in_threadpool(ui.summaries, ui.load(), int(d.ui_settings()["runs_listed"]))
    except DueError as exc:
        return _error(exc)
    return JSONResponse({"ok": True, "runs": summaries})


async def runs_post(request: Request) -> Response:
    ui = state_of(request)
    try:
        data = await _json(request)
        ui.load()  # fail fast on an invalid project
    except DueError as exc:
        return _error(exc)
    selection = data.get("selection") or None
    job = ui.jobs.start(
        ui.load, selection, label="api", retry_of=data.get("retry_of"), transport=ui.transport
    )
    return JSONResponse(
        {"ok": True, "job": job.id, "events": f"/api/jobs/{job.id}/events"}, status_code=HTTPStatus.ACCEPTED
    )


async def run_get(request: Request) -> Response:
    ui = state_of(request)
    key = str(request.path_params["run_id"])
    job = ui.jobs.get(key) or ui.jobs.by_run(key)
    if job is not None and not job.done:
        return JSONResponse({"ok": True, "running": True, "job": asdict(job)})
    try:
        summary = await run_in_threadpool(ui.summary, ui.load(), job.run_id if job and job.run_id else key)
    except DueError as exc:
        return _error(exc)
    if summary is None:
        body: dict[str, Any] = {"ok": False, "errors": ["no such run"]}
        if job is not None:
            body["job"] = asdict(job)
        return JSONResponse(body, status_code=HTTPStatus.NOT_FOUND)
    return JSONResponse({"ok": True, "running": False, "summary": summary})


async def schedules_get(request: Request) -> Response:
    ui = state_of(request)
    try:
        entries = await run_in_threadpool(devx_schedule.list_entries, ui.project_name())
    except (DueError, OSError) as exc:
        return _error(exc)
    return JSONResponse({"ok": True, "entries": [asdict(e) for e in entries]})


async def schedules_post(request: Request) -> Response:
    ui = state_of(request)
    try:
        data = await _json(request)
        expr, target = str(data.get("cron") or ""), str(data.get("target") or "")
        devx_schedule.check_cron(expr)  # raises ConfigError on a malformed expression
        msg = await run_in_threadpool(devx_schedule.add, ui.project_name(), ui.root, target, expr, ui.profile)
    except (DueError, OSError) as exc:
        return _error(exc)
    return JSONResponse({"ok": True, "message": msg})


async def schedules_delete(request: Request) -> Response:
    ui = state_of(request)
    try:
        data = await _json(request)
        removed = await run_in_threadpool(
            devx_schedule.remove, ui.project_name(), str(data.get("target") or "")
        )
    except (DueError, OSError) as exc:
        return _error(exc)
    return JSONResponse({"ok": removed})


async def secrets_post(request: Request) -> Response:
    """Store one secret in the OS keyring (never in YAML). Returns the `${keyring:…}` reference."""
    try:
        data = await _json(request)
        name, value = str(data.get("name") or ""), str(data.get("value") or "")
        if not name or not value:
            raise ConfigError([Issue("give 'name' and 'value'")])
        import keyring
    except ImportError:
        return JSONResponse(
            {
                "ok": False,
                "errors": ["the keyring extra is not installed: pip install 'due-extractor[keyring]'"],
            },
            status_code=HTTPStatus.BAD_REQUEST,
        )
    except DueError as exc:
        return _error(exc)
    service = str(d.ui_settings()["secret_service"])
    try:
        keyring.set_password(service, name, value)
    except Exception as exc:  # keyring backends raise their own types
        return _error(exc)
    return JSONResponse({"ok": True, "reference": "${keyring:" + f"{service}/{name}" + "}"})


ROUTES = [
    Route("/api/project", project),
    Route("/api/sources/{name}", source_get),
    Route("/api/sources/{name}", source_put, methods=["PUT"]),
    Route("/api/probe", probe, methods=["POST"]),
    Route("/api/preview", preview_api, methods=["POST"]),
    Route("/api/doctor", doctor_api, methods=["POST"]),
    Route("/api/plan", plan_api, methods=["POST"]),
    Route("/api/runs", runs_get),
    Route("/api/runs", runs_post, methods=["POST"]),
    Route("/api/runs/{run_id}", run_get),
    Route("/api/jobs/{job_id}/events", job_events),
    Route("/api/schedules", schedules_get),
    Route("/api/schedules", schedules_post, methods=["POST"]),
    Route("/api/schedules", schedules_delete, methods=["DELETE"]),
    Route("/api/secrets", secrets_post, methods=["POST"]),
]
