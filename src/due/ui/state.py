"""Server-side state of one `due ui` session and the helpers every route shares."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from starlette.requests import Request

from due.errors import ConfigError, Issue
from due.observe.events import Event
from due.run.runner import project_resolver, project_store
from due.spec import models as m
from due.spec.loader import PROJECT_FILE, LoadedProject, builtin_defaults, load_project
from due.spec.yamlio import load_file
from due.ui.drafts import Draft, issue_text, ui_settings
from due.ui.jobs import Jobs


async def read_form(request: Request) -> dict[str, list[str]]:
    """application/x-www-form-urlencoded only (all the UI sends), without extra dependencies."""
    body = (await request.body()).decode("utf-8", errors="replace")
    return parse_qs(body, keep_blank_values=True)


@dataclass
class UiState:
    root: Path
    profile: str | None
    token: str
    port: int
    drafts: dict[str, Draft] = field(default_factory=dict)
    jobs: Jobs = field(default_factory=lambda: Jobs(int(ui_settings()["jobs_kept"])))
    transport: Any = None
    """httpx transport for every outgoing request (tests inject a mock; None = the network)."""

    # -- project -----------------------------------------------------------

    @property
    def project_file(self) -> Path:
        return self.root / PROJECT_FILE

    def has_project(self) -> bool:
        return self.project_file.exists()

    def load(self) -> LoadedProject:
        return load_project(self.root, self.profile)

    def try_load(self) -> tuple[LoadedProject | None, list[str]]:
        if not self.has_project():
            return None, []
        try:
            return self.load(), []
        except ConfigError as exc:
            return None, [issue_text(i) for i in exc.issues if i.severity == "error"]

    def profiles(self) -> list[str]:
        if not self.has_project():
            return []
        try:
            raw = load_file(self.project_file).data
        except ConfigError:
            return []
        return sorted((raw.get("profiles") or {}).keys())

    def project_name(self) -> str:
        if self.has_project():
            try:
                return str(load_file(self.project_file).data.get("name") or self.root.name)
            except ConfigError:
                pass
        return self.root.name

    def source_files(self, project: LoadedProject | None) -> dict[str, Path]:
        """Source name → file. Falls back to a plain scan when the project does not load."""
        if project is not None:
            return {name: src.path for name, src in project.sources.items()}
        found: dict[str, Path] = {}
        for path in sorted((self.root / "sources").glob("*.yaml")):
            try:
                name = (load_file(path).data.get("source") or {}).get("name")
            except ConfigError:
                name = None
            found[str(name or path.stem)] = path
        return found

    def env(self) -> Mapping[str, str]:
        return os.environ

    # -- runs --------------------------------------------------------------

    def summaries(self, project: LoadedProject, limit: int) -> list[dict[str, Any]]:
        store = project_store(project)
        runs_dir = str(builtin_defaults()["internal"]["observe"]["runs_dir"])
        names = sorted((n for n in store.list_dir(runs_dir) if n.endswith(".json")), reverse=True)
        found: list[dict[str, Any]] = []
        for name in names[:limit]:
            summary, _ = store.read_json(f"{runs_dir}/{name}")
            if isinstance(summary, dict):
                found.append(summary)
        return found

    def summary(self, project: LoadedProject, run_id: str) -> dict[str, Any] | None:
        runs_dir = str(builtin_defaults()["internal"]["observe"]["runs_dir"])
        summary, _ = project_store(project).read_json(f"{runs_dir}/{run_id}.json")
        return summary if isinstance(summary, dict) else None

    def report(self, project: LoadedProject, run_id: str) -> bytes | None:
        rel = str(builtin_defaults()["internal"]["observe"]["report_file"]).format(run_id=run_id)
        return project_store(project).read_bytes(rel)

    # -- alerts ------------------------------------------------------------

    async def test_alert(self, project: LoadedProject, channel: str) -> tuple[bool, str]:
        from due.observe.alerts import deliver

        alerts = project.project.alerts
        if channel not in alerts.channels:
            return False, f"no alert channel named '{channel}'"
        rule = m.AlertRule.model_construct(on=["alert.test"], channels=[channel], throttle=None, enabled=None)
        test = alerts.model_copy(update={"rules": [rule]})
        event = Event("alert.test", run_id="due-ui-test", message="Test alert sent from due ui")
        delivery = await deliver(
            test,
            [event],
            run_id="due-ui-test",
            project=self.project_name(),
            resolver=project_resolver(project, self.env()),
            store=None,
            now=datetime.now(UTC),
            transport=self.transport,
        )
        if delivery.sent:
            return True, f"test alert sent to '{channel}'"
        return False, "; ".join(delivery.warnings) or "nothing was sent"


def issues_text(issues: list[Issue]) -> list[str]:
    return [issue_text(i) for i in issues]
