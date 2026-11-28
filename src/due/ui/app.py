"""The `due ui` Starlette application (ADR-008)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.staticfiles import StaticFiles

from due.ui import api, pages
from due.ui.security import ASGIApp, LocalOnly
from due.ui.state import UiState


def create_app(
    root: Path, *, token: str, port: int, profile: str | None = None, transport: Any = None
) -> ASGIApp:
    """The app wrapped in the local-only guard. `port` must be the port it is served on."""
    app = Starlette(
        routes=[
            *api.ROUTES,
            *pages.ROUTES,
            Mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static"),
        ]
    )
    app.state.ui = UiState(root.resolve(), profile, token, port, transport=transport)
    return LocalOnly(app, token=token, port=port)
