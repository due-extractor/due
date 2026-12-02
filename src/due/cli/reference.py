"""The CLI reference page (docs/reference/cli.md), rendered from the Typer app itself.

Every command, its arguments and options come from the same objects `due --help` uses, so the page can't
drift from the CLI: `python tools/gen_cli_reference.py` rewrites it, and a unit test fails when it is stale.
"""

from __future__ import annotations

from pathlib import PurePath
from typing import Any

import typer.main

from due._brand import BYLINE

TITLE = "# CLI reference"


def _kind(param: Any) -> str:
    if getattr(param, "is_flag", False):
        return "flag"
    annotation = getattr(getattr(param, "type_descriptor", None), "annotation", None)
    name = getattr(annotation, "__name__", None) or str(annotation)
    text = str(annotation) if getattr(annotation, "__args__", None) else name
    return {"str": "text", "int": "integer", "float": "number", "Path": "path"}.get(text, text).replace(
        "list[str]", "text, repeatable"
    )


def _default(param: Any) -> str:
    value = param.default
    if getattr(param, "required", False) or value is None or getattr(param, "is_flag", False):
        return ""
    if isinstance(value, PurePath):
        value = value.as_posix()
    if isinstance(value, list | tuple):
        return ", ".join(f"`{v}`" for v in value) if value else ""
    return f"`{value}`"


def _cell(text: str | None) -> str:
    return " ".join((text or "").split()).replace("|", "\\|")


def _command(path: str, cmd: Any, out: list[str]) -> None:
    out += [f"## `{path}`", "", " ".join((cmd.help or "").split()), ""]
    args = [p for p in cmd.params if not getattr(p, "opts", [""])[0].startswith("-")]
    opts = [p for p in cmd.params if getattr(p, "opts", [""])[0].startswith("-") and not p.hidden]
    usage = " ".join(
        [f"due {path}"]
        + [(f"<{a.name}>" if a.required else f"[{a.name}]") + ("…" if a.nargs == -1 else "") for a in args]
        + (["[options]"] if opts else [])
    )
    out += ["```", usage, "```", ""]
    if args:
        out += ["| Argument | Required | Type | Description |", "|---|---|---|---|"]
        out += [
            f"| `{a.name}` | {'yes' if a.required else 'no'} | {_kind(a)} | {_cell(getattr(a, 'help', ''))} |"
            for a in args
        ]
        out.append("")
    if opts:
        out += ["| Option | Type | Default | Description |", "|---|---|---|---|"]
        for o in opts:
            names = ", ".join(f"`{n}`" for n in [*o.opts, *o.secondary_opts])
            req = " **(required)**" if o.required else ""
            out.append(f"| {names} | {_kind(o)} | {_default(o)} | {_cell(o.help)}{req} |")
        out.append("")


def render_markdown() -> str:
    root = typer.main.get_command(_app())
    out = [
        TITLE,
        "",
        f"<sub>DUE · {BYLINE}</sub>",
        "",
        "> Generated from the CLI itself (`python tools/gen_cli_reference.py`). The same text is in "
        "`due <command> --help`.",
        "",
        "Every command takes `--project`/`-C` for the project folder (default: the current folder) where it "
        "applies. Exit codes: `0` success, `1` a run or check failed, `2` configuration error, `3` a safety "
        "limit was reached.",
        "",
    ]
    commands: dict[str, Any] = getattr(root, "commands", {})
    for name in sorted(commands):
        cmd = commands[name]
        if cmd.hidden:
            continue
        subs: dict[str, Any] = getattr(cmd, "commands", {})
        if subs:
            out += [f"## `{name}`", "", " ".join((cmd.help or "").split()), ""]
            for sub in sorted(subs):
                if not subs[sub].hidden:
                    _command(f"{name} {sub}", subs[sub], out)
        else:
            _command(name, cmd, out)
    return "\n".join(out).rstrip() + "\n"


def _app() -> Any:
    from due.cli.main import app  # imported late: the CLI package imports this module's siblings

    return app
