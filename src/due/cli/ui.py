"""`due ui`: start the local web UI (M8, ADR-008)."""

from __future__ import annotations

import contextlib
import webbrowser
from pathlib import Path
from typing import Annotated, Any

import typer

from due.cli.main import ConfigError_, ProfileOpt, ProjectOpt, app, out
from due.errors import ConfigError, MissingExtra
from due.spec.loader import PROJECT_FILE, builtin_defaults
from due.spec.yamlio import load_file


def _ui_config(project: Path) -> dict[str, Any]:
    """`ui.host` / `ui.port` from the project file, over the built-in defaults."""
    config: dict[str, Any] = dict(builtin_defaults()["project"]["ui"])
    file = project / PROJECT_FILE
    if file.exists():
        with contextlib.suppress(ConfigError):  # the UI still starts, and shows the problem
            config.update(load_file(file).data.get("ui") or {})
    return config


@app.command("ui")
def ui_cmd(
    project: ProjectOpt = Path(),
    profile: ProfileOpt = None,
    port: Annotated[int | None, typer.Option("--port", help="Port (default: ui.port, 8765).")] = None,
    host: Annotated[
        str | None, typer.Option("--host", help="Loopback address to bind (default: ui.host, 127.0.0.1).")
    ] = None,
    no_browser: Annotated[bool, typer.Option("--no-browser", help="Do not open a browser tab.")] = False,
) -> None:
    """Local web UI: build sources without writing YAML, preview, run, schedule. Localhost only."""
    try:
        import uvicorn

        from due.ui.app import create_app
        from due.ui.security import is_loopback, new_token
    except ImportError as exc:
        raise MissingExtra("ui", "due ui") from exc
    config = _ui_config(project)
    bind = host or str(config["host"])
    chosen = port or int(config["port"])
    if not is_loopback(bind):
        raise ConfigError_(f"due ui binds to loopback only (127.0.0.1, localhost or ::1), not '{bind}'")
    token = new_token()
    shown = f"[{bind}]" if ":" in bind else bind
    url = f"http://{shown}:{chosen}/?token={token}"
    application = create_app(project, token=token, port=chosen, profile=profile)
    out.print(f"DUE UI for {project.resolve()} · local only")
    out.print(f"open: {url}", markup=False, highlight=False)
    out.print("[dim]the token in the address signs this browser in; press Ctrl+C to stop[/dim]")
    if not no_browser:
        webbrowser.open(url)
    uvicorn.run(application, host=bind, port=chosen, log_level="warning")
