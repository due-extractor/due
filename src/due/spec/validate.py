"""`due validate`: check a project (every profile) or a single source file."""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from due.errors import ConfigError, DueError, Issue
from due.secrets import SecretRef, SecretResolver, find_refs
from due.spec.loader import PROJECT_FILE, LoadedProject, _strings, load_project, load_source
from due.spec.models import Param
from due.spec.params import check_value, param_defaults
from due.spec.yamlio import YamlDoc, load_file


@dataclass
class ProfileResult:
    profile: str
    ok: bool
    sources: int = 0
    streams: int = 0


@dataclass
class ValidationReport:
    target: Path
    profiles: list[ProfileResult] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)

    @property
    def errors(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == "error"]

    @property
    def warnings(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == "warning"]

    def add(self, issues: list[Issue]) -> None:
        seen = {(i.file, i.path, i.message) for i in self.issues}
        for issue in issues:
            if (issue.file, issue.path, issue.message) not in seen:
                self.issues.append(issue)
                seen.add((issue.file, issue.path, issue.message))


def _env_refs(files: list[Path]) -> Iterator[tuple[YamlDoc, tuple[str | int, ...], SecretRef]]:
    """Every `${NAME}`-style reference in the given files (malformed ones are reported elsewhere)."""
    for file in files:
        try:
            doc = load_file(file)
        except ConfigError:
            continue
        for path, text in _strings(doc.data):
            try:
                refs = find_refs(text)
            except DueError:
                continue
            for ref in refs:
                yield doc, path, ref


def _param_line(project_file: Path, name: str) -> int | None:
    try:
        return load_file(project_file).line_of(("params", name))
    except ConfigError:
        return None


def _param_reference_issues(params: Mapping[str, Param], files: list[Path]) -> list[Issue]:
    """Undeclared and unused placeholders, plus double defaults (SPEC §4a)."""
    if not params:
        return []
    issues: list[Issue] = []
    used: set[str] = set()
    for doc, path, ref in _env_refs(files):
        if ref.provider != "env":
            continue
        used.add(ref.name)
        line = doc.line_of(path)
        if ref.name not in params:
            issues.append(Issue(f"{ref.raw} is not declared in 'params'", doc.path, path, line, "warning"))
        elif ref.default is not None and params[ref.name].default is not None:
            issues.append(
                Issue(
                    f"{ref.raw}: inline default overrides the params default", doc.path, path, line, "warning"
                )
            )
    project_file = files[0]
    for name in sorted(set(params) - used):
        issues.append(Issue(f"param '{name}' is declared but never used", project_file, ("params", name),
                            _param_line(project_file, name), "warning"))  # fmt: skip
    return issues


def _value_issues(
    params: Mapping[str, Param], files: list[Path], resolver: SecretResolver, env: Mapping[str, str]
) -> list[Issue]:
    """--check-secrets: declared params are checked against their rules; others only for presence."""
    issues: list[Issue] = []
    project_file = files[0]
    for name, param in params.items():
        for problem in check_value(name, param, env.get(name)):
            issues.append(Issue(problem, project_file, ("params", name), _param_line(project_file, name)))
    for doc, path, ref in _env_refs(files):
        if ref.name in params:
            continue
        if not resolver.is_available(ref):
            issues.append(Issue(f"{ref.raw}: environment variable '{ref.name}' is not set", doc.path, path,
                                doc.line_of(path), "warning"))  # fmt: skip
    return issues


def validate(
    target: Path,
    *,
    profile: str | None = None,
    check_secrets: bool = False,
    allow_literal_secrets: bool = False,
    env: Mapping[str, str] | None = None,
) -> ValidationReport:
    env = os.environ if env is None else env
    target = target.resolve()
    report = ValidationReport(target)
    params: Mapping[str, Param] = {}

    if target.is_file() and target.name != PROJECT_FILE:
        src, issues = load_source(target, root=target.parent, allow_literal_secrets=allow_literal_secrets)
        report.add(issues)
        report.profiles.append(
            ProfileResult("(defaults)", src is not None, int(src is not None), len(src.streams) if src else 0)
        )
        files = [target]
        root = target.parent
    else:
        root = target.parent if target.is_file() else target
        try:
            raw = load_file(root / PROJECT_FILE).data
        except ConfigError as exc:
            report.add(exc.issues)
            return report
        names = [profile] if profile else (list(raw.get("profiles") or {}) or [None])
        for name in names:
            try:
                loaded: LoadedProject = load_project(
                    root, name, env=env, allow_literal_secrets=allow_literal_secrets
                )
                report.add(loaded.warnings)
                params = loaded.project.params  # profile-independent (cannot be set per profile)
                streams = sum(len(s.streams) for s in loaded.sources.values())
                report.profiles.append(
                    ProfileResult(loaded.profile or "(none)", True, len(loaded.sources), streams)
                )
            except ConfigError as exc:
                report.add(exc.issues)
                report.profiles.append(ProfileResult(name or "(none)", False))
        files = [root / PROJECT_FILE]
        pattern = raw.get("sources") or "sources/*.yaml"
        patterns = [pattern] if isinstance(pattern, str) else list(pattern)
        files += sorted({p for pat in patterns for p in root.glob(str(pat)) if p.is_file()})
        report.add(_param_reference_issues(params, files))

    if check_secrets:
        resolver = SecretResolver(env=env, dotenv=root / ".env", defaults=param_defaults(params))
        report.add(_value_issues(params, files, resolver, resolver.environment))
    return report
