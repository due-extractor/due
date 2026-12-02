"""`due` CLI (M1: --version, validate, config show)."""

from __future__ import annotations

import errno
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from due import __version__
from due._brand import BYLINE, PRODUCT, TAGLINE, version_line
from due.errors import (
    ConfigError,
    DueError,
    ExitCode,
    HookError,
    LimitExceeded,
    MissingExtra,
    SecretError,
)
from due.spec.loader import PROJECT_FILE, builtin_defaults, load_project
from due.spec.merge import Origins, get_path
from due.spec.validate import validate as run_validate
from due.units import format_duration, format_seconds

app = typer.Typer(
    name="due",
    help=(
        f"[bold]{PRODUCT}[/bold]: {TAGLINE}. Extract from any API into your data lake.\n\n[dim]{BYLINE}[/dim]"
    ),
    no_args_is_help=True,
    add_completion=False,
    rich_markup_mode="rich",
    pretty_exceptions_enable=False,
)
config_app = typer.Typer(
    help="Inspect effective settings and where each value comes from.", no_args_is_help=True
)
app.add_typer(config_app, name="config")
spec_app = typer.Typer(
    help="Spec reference: field tags (* mandatory / optional), JSON Schema.", no_args_is_help=True
)
app.add_typer(spec_app, name="spec")

# soft_wrap: never hard-break messages, so file paths and keys stay copy-pasteable
out = Console(highlight=False, soft_wrap=True)
err = Console(stderr=True, highlight=False, soft_wrap=True)

ProjectOpt = Annotated[Path, typer.Option("--project", "-C", help="Project directory.", show_default=False)]
ProfileOpt = Annotated[str | None, typer.Option("--profile", "-p", help="Profile to use.")]


def _version_callback(value: bool) -> None:
    if value:
        out.print(version_line(__version__))
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool, typer.Option("--version", "-V", callback=_version_callback, is_eager=True, help="Show version.")
    ] = False,
) -> None:
    """DUE: Declarative Universal Extractor."""


# ---------------------------------------------------------------- validate


@app.command("validate")
def validate_cmd(
    target: Annotated[
        Path | None, typer.Argument(help="Project directory, due_project.yaml, or a single source file.")
    ] = None,
    project: ProjectOpt = Path(),
    profile: ProfileOpt = None,
    check_secrets: Annotated[
        bool, typer.Option("--check-secrets", help="Warn about ${ENV} references that are not set.")
    ] = False,
    strict: Annotated[bool, typer.Option("--strict", help="Treat warnings as errors.")] = False,
    allow_literal_secrets: Annotated[
        bool, typer.Option("--allow-literal-secrets", help="Accept literal values in secret fields.")
    ] = False,
) -> None:
    """Validate specs: schema, references, secrets syntax, templates and hooks."""
    report = run_validate(
        target or project,
        profile=profile,
        check_secrets=check_secrets,
        allow_literal_secrets=allow_literal_secrets,
    )
    for res in report.profiles:
        mark = "[green]✔[/green]" if res.ok else "[red]✖[/red]"
        detail = f"{res.sources} source(s), {res.streams} stream(s)" if res.ok else "invalid"
        out.print(f"{mark} profile [bold]{res.profile}[/bold]: {detail}")
    for issue in report.errors:
        out.print(f"  [red]error[/red]   {escape(issue.render())}")
    for issue in report.warnings:
        out.print(f"  [yellow]warning[/yellow] {escape(issue.render())}")
    failed = bool(report.errors) or (strict and bool(report.warnings))
    summary = f"{len(report.errors)} error(s), {len(report.warnings)} warning(s)"
    out.print(f"[red]✖ {summary}[/red]" if failed else f"[green]✔ valid[/green] ({summary})")
    raise typer.Exit(ExitCode.CONFIG if failed else ExitCode.OK)


# ---------------------------------------------------------------- migrate


@app.command("migrate")
def migrate_cmd(
    project: ProjectOpt = Path(),
    check: Annotated[
        bool, typer.Option("--check", help="Change nothing; exit 1 if any file needs migrating (for CI).")
    ] = False,
) -> None:
    """Upgrade spec files to the current spec_version, keeping comments (NFR8)."""
    from due.spec.migrate import CURRENT, migrate

    reports = migrate(project, write=not check)
    marks = {"current": "[green]✔[/green]", "migrated": "[yellow]↑[/yellow]"}
    for r in reports:
        version = "?" if r.version is None else str(r.version)
        label = {"current": "up to date", "migrated": "needs migrating" if check else "migrated"}.get(
            r.status, r.status
        )
        out.print(f"{marks.get(r.status, '[red]✖[/red]')} {escape(str(r.path))}  v{version}  {label}")
        for note in r.notes:
            out.print(f"    {escape(note)}")
    problems = [r for r in reports if r.problem]
    pending = [r for r in reports if r.status == "migrated"]
    if problems:
        out.print(f"[red]✖ {len(problems)} file(s) can't be migrated[/red]")
        raise typer.Exit(ExitCode.CONFIG)
    if not pending:
        out.print(f"[green]✔ all {len(reports)} file(s) are at spec_version {CURRENT}[/green]")
    elif check:
        out.print(f"[yellow]{len(pending)} file(s) need `due migrate`[/yellow]")
        raise typer.Exit(ExitCode.FAILED)
    else:
        out.print(f"[green]✔ migrated {len(pending)} file(s) to spec_version {CURRENT}[/green]")


# ---------------------------------------------------------------- config show


def _fmt(value: Any) -> str:
    if isinstance(value, timedelta):
        return format_duration(value)
    if value is None:
        return "null"
    if isinstance(value, bool):
        return str(value).lower()
    return str(value)


def _table(title: str, values: dict[str, Any], origins: Origins) -> Table:
    table = Table(title=title, title_justify="left", show_lines=False, pad_edge=False)
    table.add_column("setting", style="bold")
    table.add_column("value")
    table.add_column("from", style="dim")
    for path in sorted(origins):
        table.add_row(".".join(path), _fmt(get_path(values, path)), origins[path])
    return table


@config_app.command("show")
def config_show(
    selection: Annotated[
        str | None, typer.Argument(help="Nothing (project), 'source', or 'source.stream'.")
    ] = None,
    project: ProjectOpt = Path(),
    profile: ProfileOpt = None,
) -> None:
    """Show effective settings and the layer each value came from (defaults, project, profile, …)."""
    loaded = load_project(project, profile)
    caption = f"profile: {loaded.profile or '(none)'} · secrets are shown as references, never values"
    if not selection:
        table = _table(f"{PROJECT_FILE} (effective)", loaded.values, loaded.origins)
    else:
        src_name, _, stream_name = selection.partition(".")
        src = loaded.sources.get(src_name)
        if src is None:
            raise ConfigError_(f"unknown source '{src_name}'; available: {', '.join(loaded.sources)}")
        if not stream_name:
            table = _table(f"source {src_name} (effective)", src.values, src.origins)
        else:
            stream = src.streams.get(stream_name)
            if stream is None:
                raise ConfigError_(f"unknown stream '{stream_name}'; available: {', '.join(src.streams)}")
            table = _table(f"stream {selection} (effective)", stream.values, stream.origins)
    table.caption = caption
    out.print(table)


class ConfigError_(DueError):
    pass


# ---------------------------------------------------------------- preview


def _parse_partition(values: list[str] | None) -> dict[str, str] | None:
    if not values:
        return None
    out: dict[str, str] = {}
    for item in values:
        key, sep, value = item.partition("=")
        if not sep:
            raise ConfigError_(f"--partition expects key=value, got '{item}'")
        out[key] = value
    return out


@app.command("preview")
def preview_cmd(
    selection: Annotated[str, typer.Argument(help="Stream to preview, as 'source.stream'.")],
    project: ProjectOpt = Path(),
    profile: ProfileOpt = None,
    limit: Annotated[int | None, typer.Option("--limit", "-n", help="Records to fetch.")] = None,
    partition: Annotated[
        list[str] | None, typer.Option("--partition", help="Matrix partition, e.g. repo=python/cpython.")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print records as NDJSON.")] = False,
) -> None:
    """Fetch the first records of a stream from the live API. Nothing is written."""
    import asyncio

    from due.preview import preview
    from due.sources import dumps_record
    from due.spec.loader import builtin_defaults

    loaded = load_project(project, profile)
    n = limit or int(builtin_defaults()["internal"]["extract"]["preview_records"])
    result = asyncio.run(preview(loaded, selection, limit=n, partition=_parse_partition(partition)))
    if as_json:
        for record in result.records:
            out.print(dumps_record(record), markup=False, highlight=False, soft_wrap=True)
        return
    where = (
        f" · partition {result.partition} (1 of {result.partitions_available})" if result.partition else ""
    )
    window = f" · window {result.window}" if result.window else ""
    out.print(
        f"[bold]{result.source}.{result.stream}[/bold]: {len(result.records)} record(s) from "
        f"{result.pages} page(s), {result.requests} request(s){where}{window}"
    )
    if not result.records:
        return
    columns = result.fields[: int(builtin_defaults()["internal"]["extract"]["preview_columns"])]
    table = Table(pad_edge=False, show_lines=False)
    for col in columns:
        table.add_column(
            escape(col),
            overflow="ellipsis",
            no_wrap=True,
            max_width=int(builtin_defaults()["internal"]["extract"]["preview_column_width"]),
        )  # due: allow-literal — display width
    for record in result.records:
        table.add_row(*(escape(_cell(record.get(col))) for col in columns))
    more = len(result.fields) - len(columns)
    if more > 0:
        table.caption = f"+{more} more field(s); use --json to see full records"
    out.print(table)


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, dict | list):
        from due.sources import dumps_record

        return dumps_record(value) if isinstance(value, dict) else str(value)
    return str(value)


# ---------------------------------------------------------------- run


_JSON_INDENT = 2  # due: allow-literal — display formatting
_STATUS_STYLE = {
    "committed": "green",
    "up_to_date": "dim",
    "planned": "cyan",
    "skipped": "yellow",
    "failed": "red",
    "limit": "yellow",
}


@app.command("run")
def run_cmd(
    selection: Annotated[
        list[str] | None,
        typer.Argument(help="Sources or streams, e.g. 'github' or 'github.issues' (default: all)."),
    ] = None,
    project: ProjectOpt = Path(),
    profile: ProfileOpt = None,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Plan units and windows; fetch nothing.")
    ] = False,
) -> None:
    """Extract streams into the lake."""
    import asyncio

    from due.run.runner import run_project

    loaded = load_project(project, profile)
    _render_run(asyncio.run(run_project(loaded, selection, dry_run=dry_run)), dry_run, _log_format(loaded))


@app.command("backfill")
def backfill_cmd(
    selection: Annotated[str, typer.Argument(help="Incremental stream, as 'source.stream'.")],
    start: Annotated[str, typer.Option("--from", help="Start (ISO date/time, UTC), inclusive.")],
    end: Annotated[str, typer.Option("--to", help="End (ISO date/time, UTC), exclusive.")],
    project: ProjectOpt = Path(),
    profile: ProfileOpt = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Plan the windows; fetch nothing.")] = False,
) -> None:
    """Re-extract an explicit time range. Existing windows are replaced; the watermark never moves back."""
    import asyncio

    from due.run.planner import backfill_windows
    from due.run.runner import run_project
    from due.spec.templating import _as_datetime

    loaded = load_project(project, profile)
    src_name, _, stream_name = selection.partition(".")
    src = loaded.sources.get(src_name)
    if src is None or stream_name not in src.streams:
        raise ConfigError_(f"unknown stream '{selection}'")
    stream = src.streams[stream_name].spec
    if stream.incremental is None:
        raise ConfigError_(f"'{selection}' is not incremental; backfill needs incremental windows")
    lo, hi = _as_datetime(start), _as_datetime(end)
    if lo >= hi:
        raise ConfigError_("--from must be earlier than --to")
    windows = {(src_name, stream_name): backfill_windows(stream, lo, hi)}
    result = asyncio.run(run_project(loaded, [selection], windows=windows, dry_run=dry_run))
    _render_run(result, dry_run, _log_format(loaded))


@app.command("retry")
def retry_cmd(
    run_id: Annotated[str, typer.Argument(help="Run whose failed units to re-run.")],
    project: ProjectOpt = Path(),
    profile: ProfileOpt = None,
) -> None:
    """Re-run only the failed units of a previous run, with their original (frozen) windows."""
    import asyncio

    from due.run.runner import run_project

    loaded = load_project(project, profile)
    _render_run(asyncio.run(run_project(loaded, retry_of=run_id)), False, _log_format(loaded))


def _log_format(loaded: Any) -> str:
    return str(loaded.project.observe.log_format)


def _render_json(result: Any, dry_run: bool) -> None:
    """`observe.log_format: json`: one JSON object per line, for log shippers (LLD §4.10)."""
    import json as _json

    for event in result.events:
        out.print(_json.dumps(event, default=str), markup=False, highlight=False, soft_wrap=True)
    for warning in result.warnings:
        line = {"event": "log.warning", "run_id": result.run_id, "severity": "warning", "message": warning}
        err.print(_json.dumps(line), markup=False, highlight=False, soft_wrap=True)
    if dry_run:
        for u in result.units:
            plan = {"event": "unit.planned", "run_id": result.run_id, "source": u.source, "stream": u.stream,
                    "partition": u.partition, "window": u.window, "status": u.status}  # fmt: skip
            out.print(_json.dumps(plan, default=str), markup=False, highlight=False, soft_wrap=True)
    raise typer.Exit(result.exit_code)


def _render_run(result: Any, dry_run: bool, log_format: str = "pretty") -> None:
    if log_format == "json":
        _render_json(result, dry_run)
    for warning in result.warnings:
        out.print(f"[yellow]warning[/yellow] {escape(warning)}")
    title = f"run {result.run_id}" + (" (dry run)" if dry_run else "")
    table = Table(pad_edge=False, title=title, title_justify="left")
    for col in (
        "stream",
        "partition",
        "window",
        "status",
        "written",
        "ins/upd",
        "skipped",
        "rejected",
        "pages",
    ):
        table.add_column(col, overflow="fold")
    for u in result.units:
        c = u.counts
        style = _STATUS_STYLE.get(u.status, "")
        marks = (" ↺" if u.superseded else "") + (" ⟳" if u.resumed else "")
        deleted = f" −{c['deleted']}" if c.get("deleted") else ""
        table.add_row(
            escape(f"{u.source}.{u.stream}"),
            escape(u.partition or ""),
            escape(u.window),
            f"[{style}]{u.status}[/{style}]{marks}",
            f"{c.get('written', '')}{deleted}",
            f"{c.get('inserted', 0)}/{c.get('updated', 0)}" if c else "",
            str(c.get("skipped_overlap", 0) + c.get("deduped", 0)) if c else "",
            str(c.get("rejected", "")),
            str(c.get("pages", "")),
        )
    table.caption = f"lake: {result.lake} · ↺ replaced the window · ⟳ resumed · −n tombstones"
    out.print(table)
    if result.budget:  # ADR-012 §2: always say which budget was used and how much of it the run needed
        peaks = [u.cost["peak_mb"] for u in result.units if isinstance(u.cost.get("peak_mb"), int | float)]
        peak = f"peak {max(peaks):,.0f} MB of " if peaks else ""
        source = str(result.budget["source"])
        hint = " — set engine.memory to change it" if source.startswith("default") else ""
        out.print(f"[dim]memory: {peak}{result.budget['mb']:,} MB budget ({source}){hint}[/dim]")
    for u in result.units:
        label = escape(f"{u.source}.{u.stream}" + (f" [{u.partition}]" if u.partition else ""))
        for e in getattr(u, "events", []):
            if e.get("event") == "pii.detected":
                text = (
                    f"PII ({e['detector']}) in field '{e['field']}' → {e['action']}; "
                    "add a pii.fields rule to decide"
                )
            elif e.get("event") == "integrity.failed":
                continue  # shown as the unit's error below
            else:
                text = str(e.get("message") or e.get("event"))
            out.print(f"[yellow]{escape(str(e.get('event')))}[/yellow] {label}: {escape(text)}")
        if u.error:
            err.print(f"[red]{label}[/red]: {escape(u.error)}")
    for e in getattr(result, "events", []):
        if e.get("event") == "lock.stale_taken":
            where = escape(f"{e.get('source')}.{e.get('stream')}")
            out.print(f"[yellow]lock.stale_taken[/yellow] {where}: took over an expired lock")
    alerts = getattr(result, "alerts", {}) or {}
    if alerts.get("sent") or alerts.get("suppressed"):
        sent = ", ".join(f"{k} ({v})" for k, v in alerts.get("sent", {}).items()) or "none"
        held = alerts.get("suppressed", 0)
        out.print(f"[dim]alerts sent to {escape(sent)}; {held} suppressed by throttle[/dim]")
    if getattr(result, "report", None):
        out.print(f"[dim]report: {escape(str(result.report))}[/dim]")
    raise typer.Exit(result.exit_code)


def _summaries(store: Any, limit: int | None = None) -> list[dict[str, Any]]:
    runs_dir = str(builtin_defaults()["internal"]["observe"]["runs_dir"])
    names = sorted(
        (n for n in store.list_dir(runs_dir) if n.endswith(".json")), reverse=True
    )  # ULIDs sort by time
    found = []
    for name in names[:limit] if limit else names:
        summary, _ = store.read_json(f"{runs_dir}/{name}")
        if isinstance(summary, dict):
            found.append(summary)
    return found


@app.command("runs")
def runs_cmd(
    project: ProjectOpt = Path(),
    profile: ProfileOpt = None,
    limit: Annotated[int | None, typer.Option("--limit", "-n", help="Most recent runs to list.")] = None,
) -> None:
    """Run history from the lake: outcome, units, records written and alerts sent."""
    from due.run.runner import project_store

    loaded = load_project(project, profile)
    count = limit or int(builtin_defaults()["internal"]["observe"]["runs_listed"])
    summaries = _summaries(project_store(loaded), count)
    if not summaries:
        out.print("no runs yet")
        return
    table = Table(pad_edge=False, title=f"last {len(summaries)} run(s)", title_justify="left")
    cols = (
        "run",
        "started",
        "profile",
        "exit",
        "units",
        "failed",
        "written",
        "peak MB",
        "time",
        "events",
        "alerts",
    )
    for col in cols:
        table.add_column(col, overflow="fold")
    for s in summaries:
        units = s.get("units", [])
        written = sum(int((u.get("counts") or {}).get("written", 0)) for u in units)
        bad = sum(1 for u in units if u.get("status") in ("failed", "limit"))
        noisy = sum(1 for e in s.get("events", []) if e.get("severity") in ("error", "warning"))
        sent = ", ".join((s.get("alerts") or {}).get("sent", {})) or "-"
        code = int(s.get("exit_code", 0))
        started = str(s.get("started_at", "")).split(".")[0].replace("T", " ")
        table.add_row(
            escape(str(s.get("run_id"))),
            escape(started),
            escape(str(s.get("profile"))),
            f"[{'green' if code == 0 else 'red'}]{code}[/]",
            str(len(units)),
            str(bad),
            f"{written:,}",
            _peak_text(s),
            _duration_text(s),
            str(noisy),
            escape(sent),
        )
    out.print(table)


def _peak_text(summary: dict[str, Any]) -> str:
    """The run's peak memory (runs from before 1.0 carry none: '-')."""
    peak = (summary.get("cost") or {}).get("peak_mb")
    return f"{peak:,.0f}" if isinstance(peak, int | float) else "-"


def _duration_text(summary: dict[str, Any]) -> str:
    try:
        started = datetime.fromisoformat(str(summary["started_at"]))
        finished = datetime.fromisoformat(str(summary["finished_at"]))
    except (KeyError, ValueError):
        return "-"
    return format_seconds((finished - started).total_seconds())


@app.command("report")
def report_cmd(
    run_id: Annotated[str, typer.Argument(help="Run whose HTML report to show (see `due runs`).")],
    project: ProjectOpt = Path(),
    profile: ProfileOpt = None,
    open_it: Annotated[bool, typer.Option("--open", help="Open it in the browser.")] = False,
) -> None:
    """Print where a run's HTML report is (downloading it from a cloud lake), optionally open it."""
    import tempfile
    import webbrowser

    from due.lake.store import LocalStore
    from due.run.runner import project_store

    loaded = load_project(project, profile)
    store = project_store(loaded)
    rel = str(builtin_defaults()["internal"]["observe"]["report_file"]).format(run_id=run_id)
    data = store.read_bytes(rel)
    if data is None:
        raise ConfigError_(f"no HTML report for run '{run_id}' (is observe.report on? see `due runs`)")
    if isinstance(store, LocalStore):
        path = store.root / rel
    else:
        path = Path(tempfile.gettempdir()) / f"due-report-{run_id}.html"
        path.write_bytes(data)
    out.print(str(path), markup=False, highlight=False)
    if open_it:
        webbrowser.open(path.resolve().as_uri())


def _stream_store(selection: str, project: Path, profile: str | None) -> tuple[Any, Any, Any]:
    from due.lake.layout import StreamLayout
    from due.run.runner import stream_store

    loaded = load_project(project, profile)
    src_name, _, stream_name = selection.partition(".")
    if src_name not in loaded.sources or stream_name not in loaded.sources[src_name].streams:
        raise ConfigError_(f"unknown stream '{selection}'")
    return loaded, stream_store(loaded, src_name, stream_name), StreamLayout(src_name, stream_name)


@app.command("unlock")
def unlock_cmd(
    selection: Annotated[str, typer.Argument(help="Stream whose lock to release, as 'source.stream'.")],
    project: ProjectOpt = Path(),
    profile: ProfileOpt = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask for confirmation.")] = False,
) -> None:
    """Force-release a stream's lock left by a crashed or killed run (ADR-006)."""
    _, store, layout = _stream_store(selection, project, profile)
    holder, _ = store.read_json(layout.lock)
    if holder is None:
        out.print(f"{escape(selection)} is not locked")
        return
    owner, expires = holder.get("owner"), holder.get("expires_at")
    out.print(f"lock held by run {holder.get('run_id')} on {owner}, expires {expires}")
    if not yes and not typer.confirm("Release it? Only do this if that run is no longer running"):
        raise typer.Exit(ExitCode.FAILED)
    store.delete(layout.lock)
    out.print(f"[green]✔[/green] released the lock on {escape(selection)}")


@app.command("state")
def state_cmd(
    action: Annotated[str, typer.Argument(help="show | reset")],
    selection: Annotated[str, typer.Argument(help="Stream, as 'source.stream'.")],
    project: ProjectOpt = Path(),
    profile: ProfileOpt = None,
    partition: Annotated[
        str | None, typer.Option("--partition", help="Partition slug (default: all).")
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask for confirmation.")] = False,
) -> None:
    """Show a stream's saved progress, or reset it so the next run starts from `incremental.start`."""
    import json as _json

    _, store, layout = _stream_store(selection, project, profile)
    names = [n.removesuffix(".json") for n in store.list_dir(f"{layout.meta}/state")]
    parts = [partition] if partition else names
    if action == "show":
        if not parts:
            out.print(f"{escape(selection)} has no saved state yet")
        for part in parts:
            state, _ = store.read_json(f"{layout.meta}/state/{part}.json")
            out.print(f"[bold]{escape(selection)}[/bold] partition {escape(part)}")
            out.print(_json.dumps(state, indent=_JSON_INDENT, default=str), markup=False, highlight=False)
        return
    if action != "reset":
        raise ConfigError_("action must be 'show' or 'reset'")
    if not parts:
        out.print(f"{escape(selection)} has no saved state")
        return
    question = f"Reset {len(parts)} partition state(s)? The next run re-extracts from the start (data stays)."
    if not yes and not typer.confirm(question):
        raise typer.Exit(ExitCode.FAILED)
    for part in parts:
        store.delete(f"{layout.meta}/state/{part}.json")
        store.remove_tree(f"{layout.meta}/keys/{part}")
    out.print(f"[green]✔[/green] reset {len(parts)} partition(s) of {escape(selection)}")


@app.command("prune")
def prune_cmd(
    project: ProjectOpt = Path(),
    profile: ProfileOpt = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="List what would be removed.")] = False,
) -> None:
    """Apply `retention` (keep_days / keep_runs): remove superseded attempts and old run summaries."""
    from due.lake.layout import StreamLayout
    from due.run.prune import prune
    from due.run.runner import Lakes, project_resolver

    loaded = load_project(project, profile)
    retention = loaded.project.retention
    if retention.keep_days is None and retention.keep_runs is None:
        out.print("retention is not configured (retention.keep_days / keep_runs); nothing to prune")
        return
    layouts = [StreamLayout(s, n) for s, src in loaded.sources.items() for n in src.streams]
    lakes = Lakes(loaded, project_resolver(loaded))
    report = prune(
        lakes.project_lake,
        layouts,
        retention,
        dry_run=dry_run,
        stream_store=lambda lay: lakes.for_stream(lay.source, lay.stream),
    )
    verb = "would remove" if dry_run else "removed"
    out.print(
        f"{verb} {len(report.removed_attempts)} superseded attempt(s) and {len(report.removed_runs)} "
        f"run summary(ies); {report.kept_current} current attempt(s) untouched"
    )
    for item in report.removed_attempts:
        out.print(f"  {escape(item)}")


# ---------------------------------------------------------------- spec fields / schema


@spec_app.command("fields")
def spec_fields(
    path: Annotated[
        str | None, typer.Argument(help="Field path prefix, e.g. 'source.auth', 'streams.*.incremental'.")
    ] = None,
    kind: Annotated[str | None, typer.Option("--kind", "-k", help="project | source | stream")] = None,
    mandatory: Annotated[
        bool, typer.Option("--mandatory", "-m", help="Only mandatory and conditional fields.")
    ] = False,
    fmt: Annotated[str, typer.Option("--format", "-f", help="table | markdown")] = "table",
) -> None:
    """List spec fields with their tag: * mandatory, * when … (conditional), or optional + default."""
    from due.spec.catalog import KINDS, catalog, find, render_markdown

    if kind is not None and kind not in KINDS:
        raise ConfigError_(f"--kind must be one of {', '.join(KINDS)}")
    entries = find(path, kind) if path else catalog(kind)
    if mandatory:
        entries = [e for e in entries if e.tag != "optional"]
    if not entries:
        raise ConfigError_(f"no fields match '{path}'")
    if fmt == "markdown":
        out.print(render_markdown(entries), markup=False, highlight=False)
        return
    if fmt != "table":
        raise ConfigError_("--format must be 'table' or 'markdown'")
    table = Table(pad_edge=False, caption="* mandatory · * when … conditional · 🔒 secret")
    for col, style in (
        ("field", "bold"),
        ("req", ""),
        ("type", "dim"),
        ("default", ""),
        ("rules", "dim"),
        ("description", ""),
    ):
        table.add_column(col, style=style, overflow="fold")
    for e in entries:
        req = {"mandatory": "[red]*[/red]", "optional": "[dim]optional[/dim]"}.get(
            e.tag, f"[yellow]* {escape(e.condition or '')}[/yellow]"
        )
        desc = e.description + (" 🔒" if e.secret else "")
        cells = [e.path, e.type, e.default_text, e.rule or "", desc]
        path, typ, default, rule, desc = (escape(c) for c in cells)  # '[bearer]' is not rich markup
        table.add_row(path, req, typ, default, rule, desc)
    out.print(table)


@spec_app.command("schema")
def spec_schema(
    kind: Annotated[str, typer.Option("--kind", "-k", help="project | source")] = "source",
    output: Annotated[
        Path | None, typer.Option("--output", "-o", help="Write to a file instead of stdout.")
    ] = None,
) -> None:
    """JSON Schema for editor autocomplete/validation; `required` lists only truly mandatory fields."""
    import json

    from due.spec.catalog import json_schema

    if kind not in ("project", "source"):
        raise ConfigError_("--kind must be 'project' or 'source'")
    schema = json_schema(kind)  # type: ignore[arg-type]
    text = json.dumps(schema, indent=2, ensure_ascii=False)  # due: allow-literal — JSON indent width
    if output:
        output.write_text(text + "\n", encoding="utf-8")
        out.print(f"[green]✔[/green] wrote {output}")
    else:
        out.print(text, markup=False, highlight=False, soft_wrap=True)


# ---------------------------------------------------------------- entry point


def ensure_utf8_output() -> None:
    """Make stdout/stderr UTF-8 when the platform default is not (e.g. Windows cp1252 when output
    is piped to CI logs or Task Scheduler). Without this, printing ✔/✖/· crashes the CLI."""
    for stream in (sys.stdout, sys.stderr):
        encoding = (getattr(stream, "encoding", None) or "").lower().replace("-", "")
        reconfigure = getattr(stream, "reconfigure", None)
        if encoding != "utf8" and callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")


def _silence_stdout() -> None:
    """After the reader closed the pipe, point stdout at devnull so interpreter shutdown is quiet."""
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
    except (OSError, ValueError):
        pass


def run() -> None:
    """Console-script entry point: maps DUE errors to exit codes and readable messages."""
    ensure_utf8_output()
    try:
        # standalone_mode=False makes click *return* exit codes (e.g. from --version) instead of exiting
        code = app(standalone_mode=False)
        sys.exit(code if isinstance(code, int) else ExitCode.OK)
    except typer.Exit as exc:
        sys.exit(exc.exit_code)
    except ConfigError as exc:
        for issue in exc.issues:
            label = "[red]error[/red]  " if issue.severity == "error" else "[yellow]warning[/yellow]"
            err.print(f"{label} {escape(issue.render())}")
        sys.exit(ExitCode.CONFIG)
    except LimitExceeded as exc:
        err.print(f"[yellow]stopped[/yellow] {escape(str(exc))}")
        sys.exit(ExitCode.LIMIT)
    except (ConfigError_, SecretError, MissingExtra, HookError) as exc:
        err.print(f"[red]error[/red] {escape(str(exc))}")
        sys.exit(ExitCode.CONFIG)
    except DueError as exc:  # runtime failures: HTTP, decoding, pagination, source errors
        err.print(f"[red]error[/red] {escape(str(exc))}")
        sys.exit(ExitCode.FAILED)
    except (typer.Abort, KeyboardInterrupt):
        err.print("aborted")
        sys.exit(ExitCode.FAILED)
    except BrokenPipeError:
        _silence_stdout()
        sys.exit(ExitCode.OK)
    except OSError as exc:
        # Windows reports a reader that closed early (`due preview … | head`) as EINVAL, not EPIPE
        if exc.errno in (errno.EPIPE, errno.EINVAL):
            _silence_stdout()
            sys.exit(ExitCode.OK)
        raise
    except Exception as exc:
        # click usage errors (typer may vendor click, so match the interface, not the class)
        show, code = getattr(exc, "show", None), getattr(exc, "exit_code", None)
        if callable(show) and isinstance(code, int):
            show()
            sys.exit(code)
        raise


# M7 developer commands register themselves on `app` (kept in their own module)
from due.cli import devx as _devx  # noqa: E402, F401

# M8 local UI command (`due ui`; imports the [ui] extra lazily)
from due.cli import ui as _ui  # noqa: E402, F401
