"""M7 developer commands: init, doctor, plan, discover, test, query, diff, schedule (LLD §7)."""

from __future__ import annotations

import asyncio
import csv
import io
import json
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.markup import escape
from rich.table import Table

from due.cli.main import ConfigError_, ProfileOpt, ProjectOpt, app, err, out
from due.spec.loader import builtin_defaults, load_project

_STATUS = {"pass": "green", "warn": "yellow", "fail": "red", "info": "dim"}


def _devx() -> dict[str, Any]:
    devx: dict[str, Any] = builtin_defaults()["internal"]["devx"]
    return devx


# ---------------------------------------------------------------- init


@app.command("init")
def init_cmd(
    directory: Annotated[Path, typer.Argument(help="Project directory (created if missing).")] = Path(),
    from_url: Annotated[
        str | None, typer.Option("--from-url", help="Draft a stream from one API URL.")
    ] = None,
    from_curl: Annotated[
        str | None, typer.Option("--from-curl", help="Draft from a curl command (quote it).")
    ] = None,
    from_har: Annotated[
        Path | None, typer.Option("--from-har", help="Draft from a browser HAR file.")
    ] = None,
    from_postman: Annotated[
        Path | None, typer.Option("--from-postman", help="Draft from a Postman collection.")
    ] = None,
    from_openapi: Annotated[
        str | None, typer.Option("--from-openapi", help="Draft from an OpenAPI file or URL.")
    ] = None,
    name: Annotated[
        str | None, typer.Option("--name", help="Source name (default: from the host or title).")
    ] = None,
    probe: Annotated[
        bool,
        typer.Option("--probe/--no-probe", help="Call the URL once to suggest records, keys and pagination."),
    ] = True,
    force: Annotated[bool, typer.Option("--force", help="Overwrite an existing source file.")] = False,
) -> None:
    """Create a project, or draft a source from a URL, curl, HAR, Postman or OpenAPI (secrets → ${…})."""
    from due.devx import init as drafting

    chosen = [x for x in (from_url, from_curl, from_har, from_postman, from_openapi) if x]
    if len(chosen) > 1:
        raise ConfigError_("use one of --from-url, --from-curl, --from-har, --from-postman, --from-openapi")
    detectors = ("email", "phone", "card", "token", "ip")
    if not chosen:
        path = drafting.write_project(directory)
        out.print(f"[green]✔[/green] created {escape(str(path))} and sources/")
        out.print("next: [bold]due init --from-url https://…[/bold] (or --from-curl / --from-openapi)")
        return
    if from_url:
        draft = drafting.from_url(from_url, name=name, probe=probe, detectors=detectors)
    elif from_curl:
        draft = drafting.from_curl(from_curl, name=name, probe=probe, detectors=detectors)
    elif from_har:
        draft = drafting.from_har(from_har, name=name, detectors=detectors)
    elif from_postman:
        draft = drafting.from_postman(from_postman, name=name)
    else:
        draft = drafting.from_openapi(str(from_openapi), name=name)
    path, created = drafting.write_draft(draft, directory, force=force)
    if created:
        out.print(f"[green]✔[/green] created {escape(str(directory / 'due_project.yaml'))}")
    out.print(f"[green]✔[/green] drafted {escape(str(path))} with {len(draft.streams)} stream(s)")
    for s in draft.streams:
        bits = [
            f"records {s.records}" if s.records else "",
            f"key {s.primary_key}" if s.primary_key else "no key yet",
            f"paginate {s.paginate['type']}" if s.paginate else "no pagination",
        ]
        out.print(f"  {escape(draft.name)}.{escape(s.name)}: " + escape(", ".join(b for b in bits if b)))
    if draft.secrets:
        out.print(
            f"[yellow]set[/yellow] {escape(', '.join(sorted(draft.secrets)))} (environment or .env) first"
        )
    try:
        load_project(directory)
        out.print("[green]✔[/green] the draft passes `due validate`")
    except Exception as exc:  # the draft is a starting point; show what to fix
        err.print(f"[yellow]the draft needs edits before it validates:[/yellow] {escape(str(exc))}")
    out.print(
        f"next: due preview {escape(draft.name)}.{escape(draft.streams[0].name)} -C {escape(str(directory))}"
    )


# ---------------------------------------------------------------- doctor / discover / plan


@app.command("doctor")
def doctor_cmd(
    selection: Annotated[str, typer.Argument(help="Stream to check, as 'source.stream'.")],
    project: ProjectOpt = Path(),
    profile: ProfileOpt = None,
) -> None:
    """Live checks: auth, records, key/cursor, pagination ends, page overlap, stable order, rate headroom."""
    from due.devx.inspect import doctor

    loaded = load_project(project, profile)
    taken, checks = asyncio.run(doctor(loaded, selection))
    title = f"doctor {selection}" + (f" [{taken.partition}]" if taken.partition else "")
    table = Table(pad_edge=False, title=title, title_justify="left")
    for col in ("check", "result", "detail"):
        table.add_column(col, overflow="fold")
    for c in checks:
        table.add_row(escape(c.name), f"[{_STATUS.get(c.status, '')}]{c.status}[/]", escape(c.detail))
    out.print(table)
    raise typer.Exit(1 if any(c.status == "fail" for c in checks) else 0)


@app.command("discover")
def discover_cmd(
    selection: Annotated[str, typer.Argument(help="Stream to sample, as 'source.stream'.")],
    project: ProjectOpt = Path(),
    profile: ProfileOpt = None,
    pages: Annotated[int | None, typer.Option("--pages", help="Pages to sample.")] = None,
) -> None:
    """Sample a few pages: list the fields found and suggest primary_key, cursor_field and PII rules."""
    from due.devx.inspect import discover

    loaded = load_project(project, profile)
    d = asyncio.run(discover(loaded, selection, pages=pages))
    n = len(d.sample.records)
    table = Table(
        pad_edge=False,
        title=f"{selection}: {n} record(s) from {len(d.sample.pages)} page(s)",
        title_justify="left",
    )
    for col in ("field", "types", "present", "unique", "example"):
        table.add_column(col, overflow="fold")
    for s in d.stats.values():
        example = next((v for v in s.values if not isinstance(v, (dict, list))), "")
        present = f"{(n - s.nulls) / max(n, 1):.0%}"
        table.add_row(
            escape(s.path),
            escape("|".join(sorted(s.types))),
            present,
            "yes" if s.values and s.unique() else "",
            escape(str(example)[: int(_devx()["example_chars"])]),
        )
    out.print(table)
    stream = d.sample.spec
    out.print("[bold]suggestions[/bold] (confirm before adding to the spec):")
    if d.primary_key:
        current = ", ".join(stream.primary_key or []) or "none"
        out.print(f"  primary_key: {escape(d.primary_key)}   [dim](spec has: {escape(current)})[/dim]")
    if d.cursor:
        out.print(
            f"  incremental: {{ cursor_field: {escape(d.cursor[0])}, cursor_type: {d.cursor[1]}, "
            "param: <since-param> }"
        )
    if d.pii:
        rules = ", ".join(f"{k}: hash" for k in d.pii)
        seen = escape(", ".join(f"{k}={v}" for k, v in d.pii.items()))
        out.print(f"  pii: {{ fields: {{ {escape(rules)} }} }}   [dim](looks like: {seen})[/dim]")
    if not (d.primary_key or d.cursor or d.pii):
        out.print("  nothing to suggest from this sample")


@app.command("plan")
def plan_cmd(
    selection: Annotated[list[str] | None, typer.Argument(help="Sources or streams (default: all).")] = None,
    project: ProjectOpt = Path(),
    profile: ProfileOpt = None,
    as_json: Annotated[
        bool, typer.Option("--json", help="Machine-readable: capacity and slots per table (orchestrators).")
    ] = False,
    capacity: Annotated[
        str, typer.Option("--capacity", help="'auto' (detect this machine) or memory=<size>,cpus=<n>.")
    ] = "auto",
    output: Annotated[Path | None, typer.Option("--output", "-o", help="With --json: write here.")] = None,
) -> None:
    """Show the units and windows a run would process, with estimated requests and time (from history),
    and the orchestrator slots each table needs on this machine (ADR-012)."""
    from due.devx.plan import plan, totals
    from due.devx.slots import parse_capacity, plan_json
    from due.units import format_duration

    loaded = load_project(project, profile)
    machine = parse_capacity(capacity)
    if as_json:
        import json

        indent = int(builtin_defaults()["internal"]["devx"]["json_indent"])
        doc = json.dumps(plan_json(loaded, machine, selection), indent=indent) + "\n"
        if output is None:
            out.print(doc, markup=False, highlight=False, end="")
        else:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(doc, encoding="utf-8")
        return
    _, rows = asyncio.run(plan(loaded, selection))
    table = Table(pad_edge=False, title="plan", title_justify="left")
    for col in ("stream", "partition", "window", "kind", "status", "requests", "time", "basis"):
        table.add_column(col, overflow="fold")
    from datetime import timedelta

    for r in rows:
        time = format_duration(timedelta(seconds=r.seconds)) if r.seconds is not None else "-"
        requests = "?" if r.requests is None else str(r.requests)
        basis = r.basis + (f" [red]{escape(r.over_limit)}[/red]" if r.over_limit else "")
        table.add_row(
            escape(f"{r.source}.{r.stream}"),
            escape(r.partition or ""),
            escape(r.window),
            r.kind,
            r.status,
            requests,
            time,
            basis,
        )
    out.print(table)
    t = totals(rows)
    unknown = f" (+{t['unknown']} without history)" if t["unknown"] else ""
    out.print(
        f"{t['planned']} of {t['units']} unit(s) to run · ~{t['requests']} request(s){unknown} · "
        f"~{format_duration(timedelta(seconds=t['seconds']))} at the configured rate limits"
    )
    sized = plan_json(loaded, machine, selection)
    slots = Table(pad_edge=False, title=f"slots on this machine: {machine.describe()}", title_justify="left")
    for col in ("table", "slots", "memory", "cpu", "basis", "after"):
        slots.add_column(col, overflow="fold")
    for row in sized["tables"]:
        slots.add_row(
            escape(row["table"]),
            f"{row['slots']}/{sized['pool_slots']}",
            f"{row['memory_mb']:,} MB",
            f"{row['cpu']:g}",
            row["basis"],
            escape(", ".join(row["after"]) or "-"),
        )
    out.print(slots)


# ---------------------------------------------------------------- test


@app.command("test")
def test_cmd(
    action: Annotated[str, typer.Argument(help="record | replay")],
    selection: Annotated[
        str | None, typer.Argument(help="Stream as 'source.stream' (replay: default all cassettes).")
    ] = None,
    project: ProjectOpt = Path(),
    profile: ProfileOpt = None,
    pages: Annotated[
        int | None, typer.Option("--pages", help="Pages to record (default: devx.cassette_pages).")
    ] = None,
) -> None:
    """Record a stream's real responses (secrets redacted); replay them offline with assertions (CI)."""
    from due.devx import cassette

    loaded = load_project(project, profile)
    if action == "record":
        if not selection:
            raise ConfigError_("record needs a stream, as 'source.stream'")
        cap = pages or int(_devx()["cassette_pages"])
        path, data = asyncio.run(cassette.record(loaded, selection, pages=cap))
        e = data["expect"]
        out.print(f"[green]✔[/green] recorded {len(data['interactions'])} response(s) to {escape(str(path))}")
        out.print(
            f"  expect: {e['records']} record(s), {e['pages']} page(s), "
            f"first key {escape(str(e['first_key']))}, "
            f"integrity {escape(json.dumps(e['integrity']))}"
        )
        out.print("  commit the cassette; CI runs: due test replay")
        return
    if action != "replay":
        raise ConfigError_("action must be 'record' or 'replay'")
    targets = [selection] if selection else cassette.all_cassettes(loaded)
    if not targets:
        raise ConfigError_(
            f"no cassettes in {_devx()['cassette_dir']}; record one with `due test record source.stream`"
        )
    failed = 0
    for target in targets:
        result = asyncio.run(cassette.replay(loaded, target))
        if result.passed:
            out.print(f"[green]PASS[/green] {escape(target)} ({result.expect.get('records')} records)")
        else:
            failed += 1
            out.print(f"[red]FAIL[/red] {escape(target)}")
            for d in result.differences:
                out.print(f"     {escape(d)}")
    out.print(f"{len(targets) - failed} passed, {failed} failed")
    raise typer.Exit(1 if failed else 0)


# ---------------------------------------------------------------- query / diff


@app.command("query")
def query_cmd(
    sql: Annotated[
        str, typer.Argument(help="SQL over views like github__issues and github__issues__latest.")
    ],
    project: ProjectOpt = Path(),
    profile: ProfileOpt = None,
    latest: Annotated[
        bool, typer.Option("--latest", help="Plain view names show the latest version per key.")
    ] = False,
    fmt: Annotated[str, typer.Option("--format", help="table | csv | json")] = "table",
) -> None:
    """SQL over the lake's current data with DuckDB (needs due-extractor[query])."""
    from due.devx.query import run_query

    loaded = load_project(project, profile)
    result = run_query(loaded, sql, latest=latest)
    if fmt == "json":
        for row in result.rows:
            out.print(
                json.dumps(dict(zip(result.columns, row, strict=True)), default=str),
                markup=False,
                highlight=False,
            )
        return
    if fmt == "csv":
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        writer.writerow(result.columns)
        writer.writerows(result.rows)
        out.print(buffer.getvalue().rstrip("\n"), markup=False, highlight=False)
        return
    cap = int(_devx()["query_limit"])
    table = Table(pad_edge=False)
    for col in result.columns:
        table.add_column(escape(col), overflow="fold")
    for row in result.rows[:cap]:
        table.add_row(*(escape(str(v)) for v in row))
    out.print(table)
    more = f" (showing {cap}; use --format csv|json for all)" if len(result.rows) > cap else ""
    out.print(f"[dim]{len(result.rows)} row(s){more}[/dim]")


@app.command("diff")
def diff_cmd(
    run_a: Annotated[str, typer.Argument(help="Older run id (see `due runs`).")],
    run_b: Annotated[str, typer.Argument(help="Newer run id.")],
    selection: Annotated[str | None, typer.Argument(help="Limit to one stream, 'source.stream'.")] = None,
    project: ProjectOpt = Path(),
    profile: ProfileOpt = None,
    as_json: Annotated[bool, typer.Option("--json", help="Machine-readable output.")] = False,
) -> None:
    """Row-level differences between the attempts two runs committed: keys added, removed and changed."""
    from due.devx.diff import diff_runs, samples

    loaded = load_project(project, profile)
    diffs = diff_runs(loaded, run_a, run_b, selection)
    if as_json:
        for d in diffs:
            out.print(json.dumps(d.__dict__, default=str), markup=False, highlight=False)
        return
    n = samples()
    for d in diffs:
        label = f"{d.source}.{d.stream}" + (f" [{d.partition}]" if d.partition else "")
        out.print(
            f"[bold]{escape(label)}[/bold] {escape(d.window_a)} → {escape(d.window_b)}: "
            f"[green]+{len(d.added)}[/green] [red]-{len(d.removed)}[/red] [yellow]~{len(d.changed)}[/yellow] "
            f"={d.unchanged}"
        )
        for sign, keys in (("+", d.added), ("-", d.removed), ("~", d.changed)):
            if keys:
                shown = ", ".join(str(k) for k in keys[:n]) + (
                    f", … {len(keys) - n} more" if len(keys) > n else ""
                )
                out.print(f"   {sign} {escape(shown)}")


# ---------------------------------------------------------------- schedule

schedule_app = typer.Typer(
    help="Register runs with cron / Task Scheduler, or export orchestrator templates (ADR-010).",
    no_args_is_help=True,
)
app.add_typer(schedule_app, name="schedule")


@schedule_app.command("add")
def schedule_add(
    target: Annotated[str, typer.Argument(help="What to run: 'all', a source or 'source.stream'.")],
    cron: Annotated[str, typer.Option("--cron", help='Cron expression, e.g. "15 6 * * *" (daily 06:15).')],
    project: ProjectOpt = Path(),
    profile: ProfileOpt = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show what would be registered.")] = False,
) -> None:
    """Register `due run <target>` with the OS scheduler (crontab, or Task Scheduler on Windows)."""
    from due.devx import schedule

    loaded = load_project(project, profile)
    what = "" if target == "all" else target
    command = schedule.due_command(loaded.root, what, profile)
    if dry_run:
        import os
        import subprocess

        detail = (
            " ".join(schedule.schtasks_schedule(cron))
            if os.name == "nt"
            else (schedule.check_cron(cron) and cron)
        )
        out.print(f"would register ({escape(str(detail))}): {escape(subprocess.list2cmdline(command))}")
        return
    done = schedule.add(loaded.project.name, loaded.root, what or "all", cron, profile)
    out.print(f"[green]✔[/green] scheduled {escape(target)}: {escape(done)}")


@schedule_app.command("list")
def schedule_list(project: ProjectOpt = Path(), profile: ProfileOpt = None) -> None:
    """List the schedules DUE created for this project."""
    from due.devx import schedule

    loaded = load_project(project, profile)
    entries = schedule.list_entries(loaded.project.name)
    if not entries:
        out.print("no schedules registered by DUE for this project")
        return
    table = Table(pad_edge=False)
    for col in ("target", "schedule", "command"):
        table.add_column(col, overflow="fold")
    for e in entries:
        table.add_row(escape(e.target), escape(e.schedule), escape(e.command))
    out.print(table)


@schedule_app.command("remove")
def schedule_remove(
    target: Annotated[str, typer.Argument(help="Target used with `due schedule add`.")],
    project: ProjectOpt = Path(),
    profile: ProfileOpt = None,
) -> None:
    """Remove a schedule DUE created (nothing else is touched)."""
    from due.devx import schedule

    loaded = load_project(project, profile)
    if schedule.remove(loaded.project.name, target):
        out.print(f"[green]✔[/green] removed the schedule for {escape(target)}")
    else:
        raise ConfigError_(f"no DUE schedule for '{target}' in this project")


@schedule_app.command("export")
def schedule_export(
    target: Annotated[str, typer.Argument(help="What to run: 'all', a source or 'source.stream'.")],
    to: Annotated[str, typer.Option("--to", help="github-actions | airflow | cloud-scheduler | eventbridge")],
    cron: Annotated[str, typer.Option("--cron", help="Cron expression (UTC).")],
    project: ProjectOpt = Path(),
    profile: ProfileOpt = None,
    output: Annotated[
        Path | None, typer.Option("--output", "-o", help="Write here (default: print).")
    ] = None,
    capacity: Annotated[
        str, typer.Option("--capacity", help="Airflow: 'auto' (detect) or memory=<size>,cpus=<n>.")
    ] = "auto",
    project_path: Annotated[
        str | None, typer.Option("--project-path", help="Airflow: the project's path where tasks run.")
    ] = None,
    due_command: Annotated[
        str, typer.Option("--due-command", help="Airflow: how tasks call DUE (e.g. /opt/due/venv/bin/due).")
    ] = "due",
) -> None:
    """Write a ready-to-commit scheduler template that calls `due run`.

    Airflow: one task per table in a pool standing for the machine; each task takes the slots its table
    measured and gets the matching DUE memory budget; a last task keeps the slots up to date (ADR-012)."""
    from due.devx import schedule

    loaded = load_project(project, profile)
    if to == "airflow":
        from due.devx.airflow import dag_file, describe
        from due.devx.analyze import safe_name
        from due.devx.slots import parse_capacity, plan_json

        machine = parse_capacity(capacity)
        selection = None if target == "all" else target.split()
        schedule.check_cron(cron)
        base = loaded.project.name if target == "all" else f"{loaded.project.name}_{target}"
        slug = safe_name(base.replace(".", "_"), "project").removeprefix("due_")
        name, text = dag_file(
            loaded, selection=selection, expr=cron, profile=profile, capacity=machine, capacity_arg=capacity,
            project_path=project_path or str(loaded.root), due=due_command, slug=slug,
        )  # fmt: skip
        plan = plan_json(loaded, machine, selection)
        if output is None:
            out.print(f"[dim]# suggested path: {escape(name)} · {describe(plan)}[/dim]")
            out.print(text, markup=False, highlight=False)
            return
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(text, encoding="utf-8")
        pool = f"due_{slug}"
        out.print(f"[green]✔[/green] wrote {escape(str(output))} · {describe(plan)}")
        out.print(f'create the pool once: airflow pools set {pool} {plan["pool_slots"]} "DUE: one machine"')
        return
    name, text = schedule.export(
        to, project=loaded.project.name, target="" if target == "all" else target, expr=cron, profile=profile
    )
    if output is None:
        out.print(f"[dim]# suggested path: {escape(name)}[/dim]")
        out.print(text, markup=False, highlight=False)
        return
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(text, encoding="utf-8")
    out.print(f"[green]✔[/green] wrote {escape(str(output))}")
