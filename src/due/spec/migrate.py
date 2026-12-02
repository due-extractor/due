"""`due migrate` (NFR8, ADR-001): bring spec files up to the current `spec_version`.

Each breaking spec change ships a step in `MIGRATIONS` that turns a version-N document into version N+1.
Steps run in order, so a file several versions old is upgraded one version at a time. Files are rewritten
with ruamel.yaml, which keeps comments, key order and quoting, and only when something changes.

Spec v1 is the first and only version so far, so `MIGRATIONS` is empty and every v1 file is current.
The command still reports files written for a newer DUE, and files without a valid `spec_version`.
"""

from __future__ import annotations

import io
from collections.abc import Callable, MutableMapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

from due.errors import MissingExtra
from due.spec import models as m
from due.spec.loader import PROJECT_FILE, builtin_defaults

Step = Callable[[MutableMapping[str, Any], str], list[str]]
"""Upgrade one document in place from version N to N+1. Gets the mapping and the file kind ("project"
or "source"); returns notes on what changed, for the report."""

MIGRATIONS: dict[int, Step] = {}
"""Version N -> the step that upgrades N to N+1. Empty: v1 is the only spec version."""

CURRENT: int = m.SPEC_VERSION

Status = Literal["current", "migrated", "newer", "invalid"]


@dataclass
class FileReport:
    path: Path
    kind: str
    version: int | None
    status: Status
    notes: list[str] = field(default_factory=list)

    @property
    def problem(self) -> bool:
        return self.status in ("newer", "invalid")


def spec_files(root: Path) -> list[tuple[Path, str]]:
    """The project file and every source file its `sources` patterns match (read raw: an old file may
    not validate under the current spec, which is why it needs migrating)."""
    project = root / PROJECT_FILE
    files: list[tuple[Path, str]] = [(project, "project")]
    try:
        raw = yaml.safe_load(project.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return files
    patterns = raw.get("sources") if isinstance(raw, dict) else None
    if patterns is None:
        patterns = builtin_defaults()["project"]["sources"]
    if isinstance(patterns, str):
        patterns = [patterns]
    found = sorted({p for pat in patterns for p in root.glob(str(pat)) if p.is_file()})
    return files + [(p, "source") for p in found]


def _version(doc: Any) -> int | None:
    value = doc.get("spec_version") if isinstance(doc, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def check_file(path: Path, kind: str, *, write: bool) -> FileReport:
    """Report one file's version; with `write`, upgrade it in place when it is older than CURRENT."""
    try:
        text = path.read_text(encoding="utf-8")
        doc = yaml.safe_load(text)
    except (OSError, yaml.YAMLError) as exc:
        return FileReport(path, kind, None, "invalid", [f"can't read it: {exc}"])
    version = _version(doc)
    if version is None:
        return FileReport(path, kind, None, "invalid", ["no spec_version (expected an integer, e.g. 1)"])
    if version > CURRENT:
        note = (
            f"written for a newer DUE (spec_version {version}; this DUE reads up to {CURRENT}): upgrade DUE"
        )
        return FileReport(path, kind, version, "newer", [note])
    if version == CURRENT:
        return FileReport(path, kind, version, "current")
    missing = [v for v in range(version, CURRENT) if v not in MIGRATIONS]
    if missing:
        return FileReport(path, kind, version, "invalid", [f"no migration from spec_version {missing[0]}"])
    upgraded, notes = _upgrade(text, kind, version)
    if write:
        path.write_text(upgraded, encoding="utf-8")
    return FileReport(path, kind, version, "migrated", notes)


def _upgrade(text: str, kind: str, version: int) -> tuple[str, list[str]]:
    try:
        from ruamel.yaml import YAML
    except ImportError as exc:  # only needed when a file actually changes
        raise MissingExtra("ui", "due migrate (rewriting a spec file with its comments kept)") from exc
    rt = YAML()
    rt.preserve_quotes = True
    doc = rt.load(text)
    notes: list[str] = []
    for v in range(version, CURRENT):
        notes += MIGRATIONS[v](doc, kind)
        doc["spec_version"] = v + 1
        notes.append(f"spec_version {v} -> {v + 1}")
    out = io.StringIO()
    rt.dump(doc, out)
    return out.getvalue(), notes


def migrate(root: Path, *, write: bool) -> list[FileReport]:
    """Every spec file of the project at `root`, upgraded in place when `write` is set."""
    return [check_file(path, kind, write=write) for path, kind in spec_files(root)]
