"""`due schedule add|list|remove|export` (ADR-010): no daemon; runs are registered with the host.

- Linux/macOS: a managed block in the user's crontab between `# >>> due:<project>:<target>` markers.
- Windows: a Task Scheduler task under `\\DUE\\<project>\\` via schtasks.exe (cron translated to
  schtasks options; expressions schtasks can't express are refused with an explanation).
- `export` writes a ready-to-commit template for GitHub Actions, Airflow, Cloud Scheduler or
  EventBridge. Overlap safety comes from run locking (ADR-006), not from the scheduler.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from due import __version__
from due._brand import BYLINE, DIST
from due.devx.analyze import safe_name
from due.errors import ConfigError, Issue
from due.spec.loader import builtin_defaults

Runner = Callable[..., subprocess.CompletedProcess[str]]
_WEEKDAYS = ["SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT"]
_CRON_FIELDS = 5  # due: allow-literal (minute hour day month weekday)


def _settings() -> dict[str, Any]:
    devx: dict[str, Any] = builtin_defaults()["internal"]["devx"]
    return devx


@dataclass
class Entry:
    target: str
    schedule: str
    command: str


def due_command(project_dir: Path, target: str, profile: str | None) -> list[str]:
    exe = shutil.which("due") or str(Path(sys.executable).with_name("due.exe" if os.name == "nt" else "due"))
    command = [exe, "run", *target.split(), "--project", str(project_dir.resolve())]
    if profile:
        command += ["--profile", profile]
    return command


def check_cron(expr: str) -> list[str]:
    fields = expr.split()
    if len(fields) != _CRON_FIELDS:
        raise ConfigError(
            [Issue(f"cron expression needs 5 fields (minute hour day month weekday), got {expr!r}")]
        )
    return fields


# ---------------------------------------------------------------- crontab (Linux / macOS)


def _markers(project: str, target: str) -> tuple[str, str]:
    s = _settings()
    return (
        str(s["cron_marker"]).format(project=project, target=target),
        str(s["cron_end_marker"]).format(project=project, target=target),
    )


def _read_crontab(run: Runner) -> str:
    done = run(["crontab", "-l"], capture_output=True, text=True, check=False)
    return done.stdout if done.returncode == 0 else ""  # "no crontab for user" → empty


def _write_crontab(run: Runner, text: str) -> None:
    done = run(["crontab", "-"], input=text, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise ConfigError([Issue(f"crontab refused the update: {done.stderr.strip()}")])


def _without_block(text: str, start: str, end: str) -> str:
    out, skipping = [], False
    for line in text.splitlines():
        if line.strip() == start:
            skipping = True
            continue
        if skipping and line.strip() == end:
            skipping = False
            continue
        if not skipping:
            out.append(line)
    return "\n".join(out).rstrip("\n") + ("\n" if out else "")


def cron_add(project: str, target: str, expr: str, command: list[str], run: Runner) -> str:
    check_cron(expr)
    start, end = _markers(project, target)
    current = _without_block(_read_crontab(run), start, end)
    line = f"{expr} {shlex.join(command)} >> /tmp/due-{safe_name(project, 'p')}-{safe_name(target, 't')}.log 2>&1"
    block = f"{start}\n{line}\n{end}\n"
    _write_crontab(run, current + block)
    return line


def cron_list(project: str | None, run: Runner) -> list[Entry]:
    entries, current = [], None
    prefix = str(_settings()["cron_marker"]).split("{project}")[0]
    for line in _read_crontab(run).splitlines():
        stripped = line.strip()
        if stripped.startswith(prefix):
            proj, _, target = stripped[len(prefix) :].partition(":")
            current = (proj, target) if (project is None or proj == project) else None
        elif current and stripped and not stripped.startswith("#"):
            fields = stripped.split(None, _CRON_FIELDS)
            entries.append(Entry(current[1], " ".join(fields[:_CRON_FIELDS]), fields[-1]))
            current = None
    return entries


def cron_remove(project: str, target: str, run: Runner) -> bool:
    start, end = _markers(project, target)
    text = _read_crontab(run)
    if start not in text:
        return False
    _write_crontab(run, _without_block(text, start, end))
    return True


# ---------------------------------------------------------------- Task Scheduler (Windows)


def schtasks_schedule(expr: str) -> list[str]:
    """schtasks /SC options for the cron shapes Task Scheduler can express."""
    minute, hour, day, month, weekday = check_cron(expr)
    if month != "*":
        raise ConfigError(
            [Issue(f"Task Scheduler can't express month restrictions in {expr!r}; use '*' for month")]
        )
    if minute.startswith("*/") and hour == day == weekday == "*":
        return ["/SC", "MINUTE", "/MO", minute.removeprefix("*/")]
    if minute.isdigit() and hour == day == weekday == "*":
        return ["/SC", "HOURLY", "/ST", f"00:{int(minute):02d}"]
    if minute.isdigit() and hour.startswith("*/") and day == weekday == "*":
        return ["/SC", "HOURLY", "/MO", hour.removeprefix("*/"), "/ST", f"00:{int(minute):02d}"]
    if minute.isdigit() and hour.isdigit():
        at = f"{int(hour):02d}:{int(minute):02d}"
        if day == "*" and weekday == "*":
            return ["/SC", "DAILY", "/ST", at]
        if day == "*":
            days = ",".join(_WEEKDAYS[int(d) % len(_WEEKDAYS)] for d in weekday.split(","))
            return ["/SC", "WEEKLY", "/D", days, "/ST", at]
        if weekday == "*" and day.replace(",", "").isdigit():
            return ["/SC", "MONTHLY", "/D", day, "/ST", at]
    raise ConfigError(
        [
            Issue(
                f"Task Scheduler can't express {expr!r}; supported: */N minutes, hourly, every N hours, "
                "daily, weekly on weekdays, monthly on days (or use `due schedule export`)"
            )
        ]
    )


def task_name(project: str, target: str) -> str:
    return "\\".join(
        [
            str(_settings()["windows_task_folder"]),
            safe_name(project, "p"),
            safe_name(target.replace(".", "_"), "t"),
        ]
    )


def win_add(project: str, target: str, expr: str, command: list[str], run: Runner) -> str:
    args = [
        "schtasks",
        "/Create",
        "/F",
        "/TN",
        task_name(project, target),
        "/TR",
        subprocess.list2cmdline(command),
        *schtasks_schedule(expr),
    ]
    done = run(args, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise ConfigError([Issue(f"schtasks refused the task: {(done.stderr or done.stdout).strip()}")])
    return subprocess.list2cmdline(args)


def win_list(project: str | None, run: Runner) -> list[Entry]:
    done = run(["schtasks", "/Query", "/FO", "CSV", "/V"], capture_output=True, text=True, check=False)
    if done.returncode != 0:
        return []
    import csv

    folder = "\\" + str(_settings()["windows_task_folder"]) + "\\"
    entries = []
    rows = list(csv.reader(done.stdout.splitlines()))
    header = rows[0] if rows else []
    col = {name: i for i, name in enumerate(header)}
    for row in rows[1:]:
        if not row or row == header:
            continue
        name = row[col.get("TaskName", 1)]
        if not name.startswith(folder):
            continue
        parts = name[len(folder) :].split("\\")
        if project is not None and parts[0] != safe_name(project, "p"):
            continue
        schedule = row[col["Schedule Type"]] if "Schedule Type" in col else ""
        command = row[col["Task To Run"]] if "Task To Run" in col else ""
        entries.append(Entry(parts[-1], schedule, command))
    return entries


def win_remove(project: str, target: str, run: Runner) -> bool:
    done = run(
        ["schtasks", "/Delete", "/F", "/TN", task_name(project, target)],
        capture_output=True,
        text=True,
        check=False,
    )
    return done.returncode == 0


# ---------------------------------------------------------------- facade


def add(
    project: str,
    project_dir: Path,
    target: str,
    expr: str,
    profile: str | None,
    *,
    run: Runner = subprocess.run,
    windows: bool | None = None,
) -> str:
    command = due_command(project_dir, target, profile)
    on_windows = os.name == "nt" if windows is None else windows
    return (
        win_add(project, target, expr, command, run)
        if on_windows
        else cron_add(project, target, expr, command, run)
    )


def list_entries(
    project: str | None, *, run: Runner = subprocess.run, windows: bool | None = None
) -> list[Entry]:
    on_windows = os.name == "nt" if windows is None else windows
    return win_list(project, run) if on_windows else cron_list(project, run)


def remove(project: str, target: str, *, run: Runner = subprocess.run, windows: bool | None = None) -> bool:
    on_windows = os.name == "nt" if windows is None else windows
    return win_remove(project, target, run) if on_windows else cron_remove(project, target, run)


# ---------------------------------------------------------------- export templates


def export(kind: str, *, project: str, target: str, expr: str, profile: str | None) -> tuple[str, str]:
    """(suggested file name, template text)."""
    check_cron(expr)
    run_args = " ".join([*target.split()] + (["--profile", profile] if profile else []))
    pin = f"{DIST}=={__version__}"
    slug = safe_name(f"{project}_{target}".replace(".", "_"), "due")
    head = f"DUE {__version__} · {BYLINE} · generated by `due schedule export --to {kind}`"
    if kind == "github-actions":
        return (
            f".github/workflows/due-{slug.replace('_', '-')}.yml",
            f"""# {head}
# Secrets: add each ${{NAME}} your specs use as a repository secret and map it under env below.
name: due {target}
on:
  schedule:
    - cron: "{expr}"   # UTC
  workflow_dispatch: {{}}
concurrency: {{ group: due-{slug.replace("_", "-")}, cancel-in-progress: false }}   # DUE also locks per stream
jobs:
  extract:
    runs-on: ubuntu-latest
    timeout-minutes: 120
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with: {{ python-version: "3.12" }}
      - run: pip install "{pin}"
      - run: due run {run_args}
        env:
          # GITHUB_TOKEN: ${{{{ secrets.GITHUB_TOKEN }}}}
          DUE_PII_SALT: ${{{{ secrets.DUE_PII_SALT }}}}
""",
        )
    if kind == "airflow":
        return (
            f"dags/due_{slug}.py",
            f'''"""{head}"""
from datetime import datetime

from airflow import DAG
from airflow.operators.bash import BashOperator

with DAG(
    dag_id="due_{slug}",
    schedule="{expr}",
    start_date=datetime(2026, 1, 1),
    catchup=False,
    max_active_runs=1,  # DUE also locks per stream
    tags=["due", "extract"],
) as dag:
    BashOperator(
        task_id="due_run",
        # install "{pin}" in the worker image; secrets come from the environment / a secrets backend
        bash_command="due run {run_args} --project /opt/airflow/due",
    )
''',
        )
    if kind == "cloud-scheduler":
        api = str(_settings()["cloud_run_api"])
        return (
            f"due-{slug}-cloud-scheduler.sh",
            f"""#!/usr/bin/env bash
# {head}
# Runs `due run` as a Cloud Run job on a schedule. Build an image that has "{pin}" and your project.
set -euo pipefail
REGION="${{REGION:-europe-west1}}"
IMAGE="${{IMAGE:?set IMAGE to your container image}}"
gcloud run jobs deploy due-{slug.replace("_", "-")} --region "$REGION" --image "$IMAGE" \\
  --command due --args run,{run_args.replace(" ", ",")},--project,/app --max-retries 0 --task-timeout 2h
gcloud scheduler jobs create http due-{slug.replace("_", "-")} --location "$REGION" --schedule "{expr}" --time-zone UTC \\
  --http-method POST \\
  --uri "{api}/projects/$(gcloud config get-value project)/locations/$REGION/jobs/due-{slug.replace("_", "-")}:run" \\
  --oauth-service-account-email "${{SCHEDULER_SA:?service account allowed to run the job}}"
""",
        )
    if kind == "eventbridge":
        import json

        minute, hour, day, month, weekday = expr.split()
        dom = "?" if weekday != "*" and day == "*" else day
        dow = "?" if dom != "?" else weekday
        container = {"containerOverrides": [{"name": "due", "command": ["due", "run", *run_args.split()]}]}
        doc = {
            "_comment": f"{head}. EventBridge Scheduler runs an ECS task with `due run`. "
            "Use: aws scheduler create-schedule --cli-input-json file://this.json (replace the ARNs)",
            "Name": f"due-{slug.replace('_', '-')}",
            "ScheduleExpression": f"cron({minute} {hour} {dom} {month} {dow} *)",
            "ScheduleExpressionTimezone": "UTC",
            "FlexibleTimeWindow": {"Mode": "OFF"},
            "Target": {
                "Arn": "arn:aws:ecs:REGION:ACCOUNT:cluster/CLUSTER",
                "RoleArn": "arn:aws:iam::ACCOUNT:role/ROLE_ALLOWED_TO_RUN_TASKS",
                "EcsParameters": {
                    "TaskDefinitionArn": "arn:aws:ecs:REGION:ACCOUNT:task-definition/due",
                    "LaunchType": "FARGATE",
                    "NetworkConfiguration": {
                        "awsvpcConfiguration": {"Subnets": ["subnet-REPLACE"], "AssignPublicIp": "DISABLED"}
                    },
                },
                "Input": json.dumps(container),
            },
        }
        return f"due-{slug}-eventbridge.json", json.dumps(doc, indent=int(_settings()["json_indent"])) + "\n"
    known = "github-actions, airflow, cloud-scheduler or eventbridge"
    raise ConfigError([Issue(f"unknown export target {kind!r}; use {known}")])
