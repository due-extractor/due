"""HTML routes of `due ui` (UI_WIREFRAMES.md). Every action calls the same engine code as the CLI."""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import asdict
from http import HTTPStatus
from pathlib import Path
from typing import Any

import yaml
from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup, escape
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response, StreamingResponse
from starlette.routing import Route

from due import __version__
from due._brand import BYLINE, PRODUCT
from due.devx import init as devx_init
from due.devx import inspect as devx_inspect
from due.devx import plan as devx_plan
from due.devx import schedule as devx_schedule
from due.errors import DueError
from due.lake.writer import check_destination
from due.preview import preview
from due.run.runner import Lakes, project_resolver
from due.spec.catalog import catalog
from due.spec.loader import builtin_defaults
from due.spec.yamlio import load_file
from due.ui import drafts as d
from due.ui.settings import save_validated, set_values
from due.ui.state import UiState, issues_text, read_form
from due.units import parse_duration

HERE = Path(__file__).parent
ENV = Environment(
    loader=FileSystemLoader(HERE / "templates"),
    autoescape=select_autoescape(default=True, default_for_string=True),
    trim_blocks=True,
    lstrip_blocks=True,
)
FIELDS = {e.path: e for e in catalog()}


def _field(path: str) -> Any:
    return FIELDS.get(path)


def _md(text: str) -> Markup:
    """Field descriptions use `code` spans; escape everything, then mark those up."""
    # the text is escaped before Markup, and only the `code` spans become tags (bandit B704)
    return Markup(re.sub(r"`([^`]*)`", r"<code>\1</code>", str(escape(text))))  # nosec B704


def _cell(value: Any) -> str:
    limit = int(d.ui_settings()["cell_chars"])
    text = value if isinstance(value, str) else json.dumps(value, default=str, ensure_ascii=False)
    return text if len(text) <= limit else text[: limit - 1] + "…"


ENV.filters["md"] = _md
ENV.globals.update(
    product=PRODUCT, byline=BYLINE, version=__version__, field=_field, cell=_cell, steps=d.STEPS,
    step_titles=d.STEP_TITLES, paginators=d.PAGINATORS, paginate_fields=d.PAGINATE_FIELDS,
    auth_types=d.AUTH_TYPES, pii_actions=d.PII_ACTIONS, check_actions=d.CHECK_ACTIONS,
    cursor_types=d.CURSOR_TYPES, grains=d.GRAINS, format_pairs=d.format_pairs,
)  # fmt: skip


def state_of(request: Request) -> UiState:
    ui: UiState = request.app.state.ui
    return ui


def render(request: Request, template: str, status: int = HTTPStatus.OK, **ctx: Any) -> HTMLResponse:
    ui = state_of(request)
    base = {
        "request": request,
        "project_name": ui.project_name(),
        "profile": ui.profile or "",
        "profiles": ui.profiles(),
        "host": request.headers.get("host", ""),
        "active_jobs": ui.jobs.active(),
    }
    html = ENV.get_template(template).render(**base, **ctx)
    return HTMLResponse(html, status_code=status)


def is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


def redirect(request: Request, url: str) -> Response:
    if is_htmx(request):
        return Response(status_code=HTTPStatus.OK, headers={"HX-Redirect": url})
    return Response(status_code=HTTPStatus.SEE_OTHER, headers={"location": url})


def _escape_errors(exc: BaseException) -> list[str]:
    return d.error_lines(exc)


# ------------------------------------------------------------------ home


async def home(request: Request) -> Response:
    ui = state_of(request)
    project, errors = ui.try_load()
    files = ui.source_files(project)
    summaries: list[dict[str, Any]] = []
    if project is not None:
        try:
            summaries = await run_in_threadpool(
                ui.summaries, project, int(builtin_defaults()["internal"]["ui"]["runs_listed"])
            )
        except DueError as exc:
            errors.append(str(exc))
    last: dict[str, dict[str, Any]] = {}
    for s in summaries:
        for u in s.get("units", []):
            last.setdefault(str(u.get("source")), s)
    rows = []
    for name, path in files.items():
        streams = (
            len(project.sources[name].streams) if project is not None and name in project.sources else None
        )
        summary = last.get(name)
        status = None
        if summary is not None:
            units = [u for u in summary.get("units", []) if u.get("source") == name]
            bad = [u for u in units if u.get("status") in ("failed", "limit")]
            warn = [
                e for e in summary.get("events", [])
                if e.get("source") == name and e.get("severity") == "warning"
            ]  # fmt: skip
            status = "fail" if bad else ("warn" if warn else "ok")
        rows.append(
            {"name": name, "file": path.name, "streams": streams, "summary": summary, "status": status}
        )
    recent = summaries[: int(d.ui_settings()["recent_runs"])]
    return render(request, "home.html", rows=rows, recent=recent, errors=errors, has_project=ui.has_project())


async def create_project(request: Request) -> Response:
    ui = state_of(request)
    if not ui.has_project():
        devx_init.write_project(ui.root)
    return redirect(request, "/")


async def set_profile(request: Request) -> Response:
    ui = state_of(request)
    form = await read_form(request)
    chosen = d.one(form, "profile")
    ui.profile = chosen if chosen in ui.profiles() else None
    return redirect(request, request.headers.get("referer") or "/")


# ------------------------------------------------------------------ wizard


async def wizard_start(request: Request) -> Response:
    return render(request, "wizard.html", draft=None, step="connect", form={}, result=None)


def wizard_page(request: Request, draft: d.Draft, step: str, issues: list[str] | None = None) -> HTMLResponse:
    ui = state_of(request)
    project, _ = d.base_project(ui.root, ui.profile)
    ctx = {
        "draft": draft,
        "step": step,
        "stream": draft.current(),
        "suggest": draft.suggestions.get(draft.stream, {}),
        "result": draft.results.get(step),
        "issues": issues,
        "yaml_text": draft.text(),
        "destination": project.project.destination if project is not None else None,
        "secret_names": sorted(draft.secrets),
        "has_keyring": _has_keyring(),
        "presets": d.ui_settings()["schedule_presets"],
    }
    return render(request, "_wizard.html" if is_htmx(request) else "wizard.html", **ctx)


def _has_keyring() -> bool:
    try:
        import keyring  # noqa: F401
    except ImportError:
        return False
    return True


async def wizard_connect(request: Request) -> Response:
    ui = state_of(request)
    form = await read_form(request)
    mode, text, name = d.one(form, "mode", "url"), d.one(form, "text"), d.one(form, "name") or None
    project, _ = d.base_project(ui.root, ui.profile)
    try:
        sd = await run_in_threadpool(d.connect, mode, text, name, d.detectors_of(project), ui.transport)
    except (DueError, ValueError, OSError) as exc:
        result = d.StepResult(False, "Could not read that", _escape_errors(exc))
        return render(
            request, "_wizard.html" if is_htmx(request) else "wizard.html",
            draft=None, step="connect", form={"mode": mode, "text": text, "name": name or ""}, result=result,
        )  # fmt: skip
    draft = d.new_draft(sd)
    ui.drafts[draft.id] = draft
    response = wizard_page(request, draft, "connect")
    response.headers["HX-Push-Url"] = f"/wizard/{draft.id}"
    return response


def _draft(request: Request) -> d.Draft | None:
    return state_of(request).drafts.get(str(request.path_params["draft_id"]))


async def wizard_get(request: Request) -> Response:
    draft = _draft(request)
    if draft is None:
        return redirect(request, "/wizard")
    step = request.query_params.get("step", "auth")
    chosen = request.query_params.get("stream")
    if chosen in draft.streams:
        draft.stream = str(chosen)
    return wizard_page(request, draft, step if step in d.STEPS else "auth")


async def wizard_post(request: Request) -> Response:
    ui = state_of(request)
    draft = _draft(request)
    if draft is None:
        return redirect(request, "/wizard")
    form = await read_form(request)
    step = d.one(form, "step", "auth")
    go = d.one(form, "go") or step
    action = d.one(form, "action")
    d.apply(draft, step, form)
    if draft.yaml_error:
        draft.results["review"] = d.StepResult(False, "YAML", [draft.yaml_error])
        return wizard_page(request, draft, "review")
    if action:
        handler = ACTIONS.get(action)
        if handler is not None:
            outcome = await handler(request, ui, draft, step)
            if isinstance(outcome, Response):
                return outcome
    return wizard_page(request, draft, go if go in d.STEPS else step)


async def _probe(request: Request, ui: UiState, draft: d.Draft, step: str) -> None:
    """Test auth / preview: fetch the first records with the real engine."""
    project, issues = d.check(draft, ui.root, ui.profile)
    if project is None:
        draft.results[step] = d.StepResult(False, "The draft does not validate yet", issues_text(issues))
        return
    limit = int(d.ui_settings()["preview_limit"])
    try:
        result = await preview(
            project, draft.selection(), limit=limit, env=draft.env(), transport=ui.transport
        )
    except DueError as exc:
        draft.results[step] = d.StepResult(False, "Request failed", _escape_errors(exc))
        return
    d.learn(draft, result.records, d.detectors_of(project))
    columns = result.fields[: int(d.ui_settings()["table_columns"])]
    folded = len(result.fields) - len(columns)
    lines = [
        f"{len(result.records)} record(s) from {result.requests} request(s); {len(result.fields)} field(s)"
    ]
    if folded > 0:
        lines.append(f"{folded} more column(s) not shown")
    if not result.records:
        lines.append("no records found: check the records selector")
    table = {"columns": columns, "rows": [[r.get(c) for c in columns] for r in result.records]}
    draft.results[step] = d.StepResult(bool(result.records), "Preview", lines, table=table)


async def _doctor(request: Request, ui: UiState, draft: d.Draft, step: str) -> None:
    project, issues = d.check(draft, ui.root, ui.profile)
    if project is None:
        draft.results[step] = d.StepResult(False, "The draft does not validate yet", issues_text(issues))
        return
    try:
        _, checks = await devx_inspect.doctor(
            project, draft.selection(), env=draft.env(), transport=ui.transport
        )
    except DueError as exc:
        draft.results[step] = d.StepResult(False, "Doctor failed", _escape_errors(exc))
        return
    rows = [{"name": c.name, "status": c.status, "message": c.detail} for c in checks]
    ok = not any(c.status == "fail" for c in checks)
    draft.results[step] = d.StepResult(ok, "Doctor", checks=rows)


async def _validate(request: Request, ui: UiState, draft: d.Draft, step: str) -> None:
    project, issues = d.check(draft, ui.root, ui.profile)
    lines = issues_text(issues)
    if project is None:
        draft.results[step] = d.StepResult(False, "Not valid yet", lines)
        return
    try:
        _, rows = await devx_plan.plan(project, [draft.name], env=draft.env())
        totals = devx_plan.totals(rows)
        lines.insert(0, f"spec valid · {totals['units']} unit(s) planned")
    except DueError as exc:
        lines += _escape_errors(exc)
    draft.results[step] = d.StepResult(True, "Validation", lines)


async def _test_write(request: Request, ui: UiState, draft: d.Draft, step: str) -> None:
    project, issues = d.check(draft, ui.root, ui.profile)
    if project is None:
        draft.results[step] = d.StepResult(False, "The draft does not validate yet", issues_text(issues))
        return

    def probe() -> str:
        src = project.sources[draft.name]
        first = next(iter(src.streams))
        check_destination(src.streams[first].spec.destination)
        store = Lakes(project, project_resolver(project, draft.env())).for_stream(draft.name, first)
        rel = "_due/ui-write-test.txt"
        store.write_bytes(rel, b"due ui write test")
        store.delete(rel)
        return store.describe()

    try:
        where = await run_in_threadpool(probe)
    except (DueError, OSError) as exc:
        draft.results[step] = d.StepResult(False, "Cannot write to the lake", _escape_errors(exc))
        return
    draft.results[step] = d.StepResult(True, "Lake", [f"can write to {where}"])


def _store_secrets(ui: UiState, draft: d.Draft) -> list[str]:
    """Move the typed secrets out of memory: OS keyring or the project's .env. Returns notes."""
    used = {n for n in draft.secrets if "${" + n + "}" in draft.text()}
    if not used:
        return []
    if draft.secret_store == "keyring":
        import keyring

        service = str(d.ui_settings()["secret_service"])
        text = draft.text()
        for name in sorted(used):
            keyring.set_password(service, name, draft.secrets[name])
            text = text.replace("${" + name + "}", "${keyring:" + f"{service}/{name}" + "}")
        draft.spec = d.yaml_load(text)
        return [f"saved {', '.join(sorted(used))} in the OS keyring (service '{service}')"]
    if draft.secret_store == "dotenv":
        env_file = ui.root / str(d.ui_settings()["dotenv_file"])
        existing = env_file.read_text(encoding="utf-8") if env_file.exists() else ""
        keep = [ln for ln in existing.splitlines() if ln.split("=", 1)[0].strip() not in used]
        keep += [f"{n}={draft.secrets[n]}" for n in sorted(used)]
        env_file.write_text("\n".join(keep) + "\n", encoding="utf-8")
        ignore = ui.root / ".gitignore"
        lines = ignore.read_text(encoding="utf-8").splitlines() if ignore.exists() else []
        if env_file.name not in lines:
            ignore.write_text("\n".join([*lines, env_file.name]) + "\n", encoding="utf-8")
        return [f"saved {', '.join(sorted(used))} in {env_file.name} (git-ignored)"]
    return [f"set {', '.join(sorted(used))} in the environment before running"]


async def _save(request: Request, ui: UiState, draft: d.Draft, step: str, then: str = "") -> Response | None:
    _, issues = d.check(draft, ui.root, ui.profile)
    errors = [i for i in issues if i.severity == "error"]
    if errors:
        draft.results["review"] = d.StepResult(False, "Fix these before saving", issues_text(errors))
        return wizard_page(request, draft, "review")
    target = ui.root / "sources" / f"{draft.name}.yaml"
    if target.exists() and d.one(await read_form(request), "overwrite") != "yes":
        draft.results["review"] = d.StepResult(
            False,
            "Not saved",
            [f"{target.name} already exists: tick 'replace the existing file' to overwrite it"],
        )
        return wizard_page(request, draft, "review")
    notes: list[str] = []
    if not ui.has_project():
        devx_init.write_project(ui.root)
        notes.append("created due_project.yaml")
    try:
        notes += _store_secrets(ui, draft)
    except Exception as exc:  # keyring backends raise their own types
        draft.results["review"] = d.StepResult(False, "Could not store the secret", [str(exc)])
        return wizard_page(request, draft, "review")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(draft.text(), encoding="utf-8")
    notes.insert(0, f"saved sources/{target.name}")
    draft.secrets.clear()
    if then == "run":
        job = ui.jobs.start(
            ui.load, [draft.name], label=f"{draft.name} (from the wizard)", transport=ui.transport
        )
        ui.drafts.pop(draft.id, None)
        return redirect(request, f"/jobs/{job.id}")
    if then == "schedule" and draft.schedule:
        try:
            msg = await run_in_threadpool(
                devx_schedule.add, ui.project_name(), ui.root, draft.name, draft.schedule, ui.profile
            )
            notes.append(msg)
        except (DueError, OSError) as exc:
            notes += [f"saved, but scheduling failed: {line}" for line in _escape_errors(exc)]
    draft.results["review"] = d.StepResult(True, "Saved", notes)
    return wizard_page(request, draft, "review")


async def _save_plain(request: Request, ui: UiState, draft: d.Draft, step: str) -> Response | None:
    return await _save(request, ui, draft, step)


async def _save_run(request: Request, ui: UiState, draft: d.Draft, step: str) -> Response | None:
    return await _save(request, ui, draft, step, "run")


async def _save_schedule(request: Request, ui: UiState, draft: d.Draft, step: str) -> Response | None:
    return await _save(request, ui, draft, step, "schedule")


ACTIONS: dict[str, Callable[..., Any]] = {
    "probe": _probe,
    "preview": _probe,
    "doctor": _doctor,
    "validate": _validate,
    "test_write": _test_write,
    "save": _save_plain,
    "save_run": _save_run,
    "save_schedule": _save_schedule,
}


# ------------------------------------------------------------------ existing sources


async def source_get(request: Request) -> Response:
    ui = state_of(request)
    name = str(request.path_params["name"])
    project, _ = ui.try_load()
    path = ui.source_files(project).get(name)
    if path is None:
        return render(
            request,
            "message.html",
            HTTPStatus.NOT_FOUND,
            title="Not found",
            lines=[f"no source named '{name}'"],
        )
    streams = list(project.sources[name].streams) if project is not None and name in project.sources else []
    return render(
        request, "source.html", name=name, file=path.name, text=path.read_text(encoding="utf-8"),
        streams=streams, result=None,
    )  # fmt: skip


async def source_post(request: Request) -> Response:
    ui = state_of(request)
    name = str(request.path_params["name"])
    project, _ = ui.try_load()
    path = ui.source_files(project).get(name)
    if path is None:
        return render(
            request,
            "message.html",
            HTTPStatus.NOT_FOUND,
            title="Not found",
            lines=[f"no source named '{name}'"],
        )
    form = await read_form(request)
    text, action, stream = d.one(form, "yaml"), d.one(form, "action", "validate"), d.one(form, "stream")
    result: d.StepResult
    if action == "save":
        ok, issues = save_validated(ui.root, path, text.rstrip() + "\n", ui.profile)
        result = d.StepResult(
            ok, "Saved" if ok else "Not saved (the file is unchanged)", issues_text(list(issues))
        )
    else:
        try:
            spec = d.yaml_load(text) if text else {}
        except yaml.YAMLError:
            spec = {}  # the loader below reports the syntax error with its line
        draft = d.Draft("edit", spec, raw=text)
        loaded, issues = d.check(draft, ui.root, ui.profile)
        if loaded is None:
            result = d.StepResult(False, "Not valid", issues_text(issues))
        elif action == "validate":
            result = d.StepResult(True, "Valid", issues_text(issues) or ["no problems found"])
        else:
            draft.stream = stream
            await ACTIONS["doctor" if action == "doctor" else "preview"](request, ui, draft, "edit")
            result = draft.results["edit"]
    streams = list(project.sources[name].streams) if project is not None and name in project.sources else []
    ctx: dict[str, Any] = {
        "name": name,
        "file": path.name,
        "text": text,
        "streams": streams,
        "result": result,
        "stream": stream,
    }
    return render(request, "_source.html" if is_htmx(request) else "source.html", **ctx)


async def source_run(request: Request) -> Response:
    ui = state_of(request)
    name = str(request.path_params["name"])
    job = ui.jobs.start(ui.load, [name], label=name, transport=ui.transport)
    return redirect(request, f"/jobs/{job.id}")


# ------------------------------------------------------------------ runs and live jobs


async def runs_list(request: Request) -> Response:
    ui = state_of(request)
    project, errors = ui.try_load()
    summaries = []
    if project is not None:
        summaries = await run_in_threadpool(ui.summaries, project, int(d.ui_settings()["runs_listed"]))
    return render(request, "runs.html", summaries=summaries, errors=errors)


async def run_detail(request: Request) -> Response:
    ui = state_of(request)
    run_id = str(request.path_params["run_id"])
    project, errors = ui.try_load()
    summary = await run_in_threadpool(ui.summary, project, run_id) if project is not None else None
    if summary is None or project is None:
        return render(
            request,
            "message.html",
            HTTPStatus.NOT_FOUND,
            title="Not found",
            lines=[f"no run '{run_id}'", *errors],
        )
    has_report = await run_in_threadpool(ui.report, project, run_id) is not None
    return render(request, "run.html", s=summary, has_report=has_report)


async def run_report(request: Request) -> Response:
    ui = state_of(request)
    project, _ = ui.try_load()
    data = (
        await run_in_threadpool(ui.report, project, str(request.path_params["run_id"])) if project else None
    )
    if data is None:
        return render(
            request, "message.html", HTTPStatus.NOT_FOUND, title="Not found", lines=["no report for this run"]
        )
    # The report is self-contained HTML with inline CSS and no scripts.
    csp = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'none'"
    return HTMLResponse(data.decode("utf-8"), headers={"content-security-policy": csp})


async def run_retry(request: Request) -> Response:
    ui = state_of(request)
    run_id = str(request.path_params["run_id"])
    job = ui.jobs.start(ui.load, None, label=f"retry of {run_id}", retry_of=run_id, transport=ui.transport)
    return redirect(request, f"/jobs/{job.id}")


async def run_all(request: Request) -> Response:
    ui = state_of(request)
    job = ui.jobs.start(ui.load, None, label="all sources", transport=ui.transport)
    return redirect(request, f"/jobs/{job.id}")


async def job_page(request: Request) -> Response:
    ui = state_of(request)
    job = ui.jobs.get(str(request.path_params["job_id"]))
    if job is None:
        return render(
            request,
            "message.html",
            HTTPStatus.NOT_FOUND,
            title="Not found",
            lines=["that run is no longer in memory"],
        )
    return render(request, "job.html", job=job)


async def job_events(request: Request) -> Response:
    ui = state_of(request)
    job = ui.jobs.get(str(request.path_params["job_id"]))
    if job is None:
        return Response(status_code=HTTPStatus.NOT_FOUND)
    poll = parse_duration(str(d.ui_settings()["sse_poll"])).total_seconds()

    async def stream() -> AsyncIterator[str]:
        sent = 0
        while True:
            events = job.events[sent:]
            for event in events:
                yield f"data: {json.dumps(event, default=str)}\n\n"
            sent += len(events)
            if job.done and sent >= len(job.events):
                return
            if await request.is_disconnected():
                return
            await asyncio.sleep(poll)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"cache-control": "no-store"})


# ------------------------------------------------------------------ schedules


async def schedules(request: Request) -> Response:
    ui = state_of(request)
    return await _schedules_page(request, ui, None)


async def _schedules_page(request: Request, ui: UiState, result: d.StepResult | None) -> Response:
    project, _ = ui.try_load()
    try:
        entries = await run_in_threadpool(devx_schedule.list_entries, ui.project_name())
        listing_error = None
    except (DueError, OSError) as exc:
        entries, listing_error = [], str(exc)
    sources = sorted(ui.source_files(project))
    return render(
        request, "schedules.html", entries=[asdict(e) for e in entries], listing_error=listing_error,
        sources=sources, result=result, presets=d.ui_settings()["schedule_presets"], on_windows=os.name == "nt",
    )  # fmt: skip


async def schedules_post(request: Request) -> Response:
    ui = state_of(request)
    form = await read_form(request)
    action, target = d.one(form, "action", "add"), d.one(form, "target", "all")
    run_target = "" if target == "all" else target
    try:
        if action == "remove":
            removed = await run_in_threadpool(devx_schedule.remove, ui.project_name(), d.one(form, "target"))
            result = d.StepResult(removed, "Removed" if removed else "Nothing removed", [])
        else:
            kind = d.one(form, "schedule_kind", "daily")
            presets = {str(k): str(v) for k, v in d.ui_settings()["schedule_presets"].items()}
            expr = d.one(form, "cron") if kind == "custom" else presets.get(kind, "")
            devx_schedule.check_cron(expr)  # raises ConfigError on a malformed expression
            msg = await run_in_threadpool(
                devx_schedule.add, ui.project_name(), ui.root, run_target, expr, ui.profile
            )
            result = d.StepResult(True, "Scheduled", [msg])
    except (DueError, OSError) as exc:
        result = d.StepResult(False, "Scheduling failed", _escape_errors(exc))
    return await _schedules_page(request, ui, result)


# ------------------------------------------------------------------ settings


async def settings_page(request: Request, result: d.StepResult | None = None) -> Response:
    ui = state_of(request)
    project, errors = ui.try_load()
    text = ui.project_file.read_text(encoding="utf-8") if ui.has_project() else ""
    return render(
        request, "settings.html", project=project.project if project is not None else None, errors=errors,
        text=text, result=result, formats=("ndjson", "csv", "parquet", "avro"),
        compressions=("none", "gzip", "zstd", "snappy"), detectors=("email", "phone", "card", "token", "ip"),
    )  # fmt: skip


def _block_path(ui: UiState, block: str) -> tuple[str, ...]:
    """Where a settings form writes: the active profile's block when that profile sets it (it would
    override a top-level change), else the top level."""
    project, _ = ui.try_load()
    profile = project.profile if project is not None else ""
    raw = load_file(ui.project_file).data
    if profile and block in ((raw.get("profiles") or {}).get(profile) or {}):
        return ("profiles", profile, block)
    return (block,)


async def settings_get(request: Request) -> Response:
    return await settings_page(request)


async def settings_post(request: Request) -> Response:
    ui = state_of(request)
    if not ui.has_project():
        return await settings_page(
            request, d.StepResult(False, "No project yet", ["create the project first"])
        )
    form = await read_form(request)
    action = d.one(form, "action")
    old = ui.project_file.read_text(encoding="utf-8")
    if action == "test_alert":
        project, errors = ui.try_load()
        if project is None:
            return await settings_page(request, d.StepResult(False, "Project does not load", errors))
        ok, msg = await ui.test_alert(project, d.one(form, "channel"))
        return await settings_page(request, d.StepResult(ok, "Test alert", [msg]))
    if action == "destination":
        base = _block_path(ui, "destination")
        updates: dict[tuple[str, ...], Any] = {
            (*base, "url"): d.one(form, "url") or None,
            (*base, "format"): d.one(form, "format") or None,
            (*base, "compression"): d.one(form, "compression") or None,
        }
        new = set_values(old, updates)
    elif action == "pii":
        base = _block_path(ui, "pii")
        detect = form.get("detect", [])
        new = set_values(
            old, {(*base, "default_action"): d.one(form, "default_action") or None, (*base, "detect"): detect}
        )
    elif action == "yaml":
        new = d.one(form, "yaml").rstrip() + "\n"
    else:
        return await settings_page(request)
    ok, issues = save_validated(ui.root, ui.project_file, new, ui.profile)
    title = "Saved (comments kept)" if ok else "Not saved (the file is unchanged)"
    return await settings_page(request, d.StepResult(ok, title, issues_text(list(issues))))


ROUTES = [
    Route("/", home),
    Route("/project", create_project, methods=["POST"]),
    Route("/profile", set_profile, methods=["POST"]),
    Route("/wizard", wizard_start),
    Route("/wizard", wizard_connect, methods=["POST"]),
    Route("/wizard/{draft_id}", wizard_get),
    Route("/wizard/{draft_id}", wizard_post, methods=["POST"]),
    Route("/sources/{name}", source_get),
    Route("/sources/{name}", source_post, methods=["POST"]),
    Route("/sources/{name}/run", source_run, methods=["POST"]),
    Route("/run", run_all, methods=["POST"]),
    Route("/runs", runs_list),
    Route("/runs/{run_id}", run_detail),
    Route("/runs/{run_id}/report", run_report),
    Route("/runs/{run_id}/retry", run_retry, methods=["POST"]),
    Route("/jobs/{job_id}", job_page),
    Route("/jobs/{job_id}/events", job_events),
    Route("/schedules", schedules),
    Route("/schedules", schedules_post, methods=["POST"]),
    Route("/settings", settings_get),
    Route("/settings", settings_post, methods=["POST"]),
]
