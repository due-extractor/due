"""Round-trip edits of `due_project.yaml` from the settings screen (ADR-008).

ruamel.yaml keeps hand-written comments, ordering and quoting. Every edit is validated by loading the
project afterwards; a change that does not validate is rolled back and its problems are reported.
"""

from __future__ import annotations

import io
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from due.errors import ConfigError, Issue
from due.spec.loader import load_project


def _yaml() -> Any:
    from ruamel.yaml import YAML

    rt = YAML(typ="rt")
    rt.preserve_quotes = True
    rt.width = sys.maxsize  # never re-wrap long values
    return rt


def set_values(text: str, updates: Mapping[tuple[str, ...], Any]) -> str:
    """Apply `{(key, sub, …): value}`; a value of None removes the key."""
    rt = _yaml()
    doc = rt.load(text) or {}
    for path, value in updates.items():
        node = doc
        for key in path[:-1]:
            if key not in node or not hasattr(node[key], "keys"):
                node[key] = {}
            node = node[key]
        if value is None:
            node.pop(path[-1], None)
        else:
            node[path[-1]] = value
    out = io.StringIO()
    rt.dump(doc, out)
    return out.getvalue()


def save_validated(
    root: Path, file: Path, new_text: str, profile: str | None
) -> tuple[bool, Sequence[Issue]]:
    """Write `new_text`, check the project loads, restore the old text when it does not."""
    old = file.read_text(encoding="utf-8") if file.exists() else None
    file.write_text(new_text, encoding="utf-8")
    try:
        load_project(root, profile)
    except ConfigError as exc:
        if old is None:
            file.unlink()
        else:
            file.write_text(old, encoding="utf-8")
        return False, [i for i in exc.issues if i.severity == "error"]
    return True, []
