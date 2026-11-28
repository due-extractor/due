"""The new-source wizard's working copy (UI_WIREFRAMES §2–9).

A draft is a plain spec dict (exactly what will be written to `sources/<name>.yaml`) plus what must
never be written there: the secret values typed in the UI, kept in memory until Save stores them in
the OS keyring or the project's `.env`. Every step applies its form fields to the dict; validation,
preview, doctor and plan run the real engine on a temporary copy of the file.
"""

from __future__ import annotations

import math
import os
import tempfile
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from due import __version__
from due._brand import BYLINE, PRODUCT
from due.devx import init as devx_init
from due.devx.analyze import field_stats, safe_name, suggest_cursor, suggest_pii, suggest_primary_key
from due.errors import ConfigError, DueError, Issue
from due.spec import models as m
from due.spec.loader import (
    PROJECT_FILE,
    LoadedProject,
    builtin_defaults,
    load_project,
    load_source,
)
from due.spec.merge import layered_merge

STEPS = ("connect", "auth", "request", "records", "keys", "integrity", "schedule", "review")
STEP_TITLES = {
    "connect": "Connect",
    "auth": "Auth",
    "request": "Request & pages",
    "records": "Records",
    "keys": "Keys & incremental",
    "integrity": "Integrity & PII",
    "schedule": "Destination & schedule",
    "review": "Review",
}
PAGINATORS = ("none", "page_number", "offset_limit", "cursor", "next_url", "link_header")
PAGINATE_FIELDS = {
    "page_number": ("param", "size_param", "size", "start", "total_pages_path"),
    "offset_limit": ("offset_param", "limit_param", "limit", "start", "total_path"),
    "cursor": ("cursor_path", "param", "has_more_path"),
    "next_url": ("next_path",),
    "link_header": ("rel",),
    "none": (),
}
INT_FIELDS = frozenset({"size", "start", "limit"})
AUTH_TYPES = ("none", "api_key", "bearer", "basic")
SECRET_STORES = ("keyring", "dotenv", "env")
PII_ACTIONS = ("hash", "mask", "drop", "allow")
CHECK_ACTIONS = ("warn", "fail")
CURSOR_TYPES = ("iso8601", "epoch", "epoch_ms", "int", "date")
GRAINS = ("day", "hour", "run")


def ui_settings() -> dict[str, Any]:
    ui: dict[str, Any] = builtin_defaults()["internal"]["ui"]
    return ui


Form = Mapping[str, list[str]]


def one(form: Form, key: str, default: str = "") -> str:
    values = form.get(key)
    return values[-1].strip() if values else default


def _int(text: str) -> int | None:
    try:
        return int(text)
    except ValueError:
        return None


def _float(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None


def parse_pairs(text: str) -> dict[str, Any]:
    """`key=value` lines (or `key: value`) → dict; integers stay integers."""
    out: dict[str, Any] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        sep = "=" if "=" in line else ":"
        key, _, value = line.partition(sep)
        key, value = key.strip(), value.strip()
        if key:
            number = _int(value)
            out[key] = number if number is not None and value.lstrip("-").isdigit() else value
    return out


def format_pairs(values: Mapping[str, Any] | None) -> str:
    return "\n".join(f"{k}={v}" for k, v in (values or {}).items())


# ------------------------------------------------------------------ draft → spec


def spec_from_draft(sd: devx_init.SourceDraft) -> dict[str, Any]:
    """The same choices `due init` would write, as a dict (comments are added on save)."""
    source: dict[str, Any] = {"name": sd.name, "base_url": sd.base_url}
    if sd.headers:
        source["headers"] = dict(sd.headers)
    if sd.auth:
        source["auth"] = dict(sd.auth)
    streams: dict[str, Any] = {}
    for s in sd.streams:
        request: dict[str, Any] = {}
        if s.method != "GET":
            request["method"] = s.method
        request["path"] = s.path
        if s.params:
            request["params"] = dict(s.params)
        if s.headers:
            request["headers"] = dict(s.headers)
        if s.body is not None:
            request["json"] = s.body
        stream: dict[str, Any] = {"request": request}
        if s.records:
            stream["records"] = s.records
        if s.paginate:
            stream["paginate"] = dict(s.paginate)
        if s.primary_key:
            stream["primary_key"] = [s.primary_key]
        stream["full_refresh"] = {"grain": "day"}
        if s.pii:
            stream["pii"] = {"fields": dict.fromkeys(s.pii, "hash")}
        streams[s.name] = stream
    return {"spec_version": m.SPEC_VERSION, "source": source, "streams": streams}


def yaml_load(text: str) -> dict[str, Any]:
    """Parse spec text for the UI (strict validation happens in the real loader afterwards)."""
    data = yaml.safe_load(text)
    return data if isinstance(data, dict) else {}


def dump_spec(spec: Mapping[str, Any]) -> str:
    today = datetime.now(UTC).date().isoformat()
    header = f"# Built with `due ui` on {today} · {PRODUCT} {__version__} · {BYLINE}\n"
    return header + yaml.safe_dump(dict(spec), sort_keys=False, allow_unicode=True, width=math.inf)


# ------------------------------------------------------------------ the draft


@dataclass
class StepResult:
    ok: bool | None = None
    title: str = ""
    lines: list[str] = field(default_factory=list)
    checks: list[dict[str, str]] = field(default_factory=list)
    table: dict[str, Any] | None = None


@dataclass
class Draft:
    id: str
    spec: dict[str, Any]
    origin: str = ""
    secrets: dict[str, str] = field(default_factory=dict)
    """Placeholder name → value typed in the UI (memory only until Save)."""
    secret_store: str = "dotenv"
    stream: str = ""
    schedule: str = ""
    """Cron expression to register on 'Save & schedule' ('' = none)."""
    suggestions: dict[str, dict[str, Any]] = field(default_factory=dict)
    """Per stream: primary_key / cursor / pii / fields found in the last preview."""
    results: dict[str, StepResult] = field(default_factory=dict)
    yaml_error: str | None = None
    raw: str | None = None
    """Exact file text, when editing an existing source (validated as typed, comments and all)."""

    # -- accessors ------------------------------------------------------

    @property
    def name(self) -> str:
        return str(self.spec.get("source", {}).get("name", ""))

    @property
    def source(self) -> dict[str, Any]:
        src: dict[str, Any] = self.spec.setdefault("source", {})
        return src

    @property
    def streams(self) -> dict[str, Any]:
        streams: dict[str, Any] = self.spec.setdefault("streams", {})
        return streams

    def current(self) -> dict[str, Any]:
        if self.stream not in self.streams:
            self.stream = next(iter(self.streams), "")
        stream: dict[str, Any] = self.streams.get(self.stream, {})
        return stream

    def selection(self) -> str:
        return f"{self.name}.{self.current() and self.stream}"

    def text(self) -> str:
        return self.raw if self.raw is not None else dump_spec(self.spec)

    def env(self) -> dict[str, str]:
        return {**os.environ, **self.secrets}

    def placeholder(self, suffix: str) -> str:
        return f"{safe_name(self.name, 'source').upper()}_{suffix}"


def new_draft(sd: devx_init.SourceDraft) -> Draft:
    draft = Draft(uuid.uuid4().hex, spec_from_draft(sd), origin=sd.origin)
    draft.secrets.update(sd.probe_secrets)
    draft.stream = next(iter(draft.streams), "")
    lines = [*sd.notes]
    for s in sd.streams:
        detail = f"{s.name}: {s.method} {s.path}"
        if s.sampled is not None:
            detail += f" · {s.sampled} record(s) at '{s.records}'"
        if s.paginate_reason:
            detail += f" · paging: {s.paginate_reason}"
        lines.append(detail)
        lines += [f"{s.name}: {n}" for n in s.notes]
        draft.suggestions[s.name] = {
            "primary_key": s.primary_key,
            "cursor": list(s.cursor) if s.cursor else None,
            "pii": dict(s.pii),
            "fields": [],
        }
    failed = any("failed" in n or "HTTP" in n for s in sd.streams for n in s.notes)
    draft.results["connect"] = StepResult(not failed, "Probe", lines)
    return draft


def connect(
    mode: str, text: str, name: str | None, detectors: tuple[str, ...], transport: Any = None
) -> devx_init.SourceDraft:
    """Run the matching `due init` importer. Pasted documents go through a temporary file."""
    text = text.strip()
    if not text:
        raise ConfigError([Issue("paste a URL, a curl command or a document first")])
    if mode == "url":
        return devx_init.from_url(text, name=name, detectors=detectors, transport=transport)
    if mode == "curl":
        return devx_init.from_curl(text, name=name, detectors=detectors, transport=transport)
    if mode == "openapi" and text.startswith(("http://", "https://")) and "\n" not in text:
        return devx_init.from_openapi(text, name=name, transport=transport)
    importers = {"openapi": devx_init.from_openapi, "postman": devx_init.from_postman, "har": None}
    if mode not in importers:
        raise ConfigError([Issue(f"unknown start mode '{mode}'")])
    with tempfile.TemporaryDirectory(prefix="due-ui-") as tmp:
        path = Path(tmp) / f"import.{'yaml' if mode == 'openapi' and not text.startswith('{') else 'json'}"
        path.write_text(text, encoding="utf-8")
        if mode == "har":
            return devx_init.from_har(path, name=name, detectors=detectors)
        if mode == "postman":
            return devx_init.from_postman(path, name=name)
        return devx_init.from_openapi(str(path), name=name)


# ------------------------------------------------------------------ applying step forms


def apply_auth(draft: Draft, form: Form) -> None:
    kind = one(form, "auth_type", "none")
    if kind not in AUTH_TYPES:
        return
    store = one(form, "secret_store", draft.secret_store)
    draft.secret_store = store if store in SECRET_STORES else draft.secret_store
    old = dict(draft.source.get("auth") or {})
    secret = one(form, "secret")
    if kind == "none":
        draft.source.pop("auth", None)
        return
    suffix = {"api_key": "API_KEY", "bearer": "TOKEN", "basic": "PASSWORD"}[kind]
    key = {"api_key": "value", "bearer": "token", "basic": "password"}[kind]
    ref = str(old.get(key) or "") if old.get("type") == kind else ""
    if secret or not ref:
        name = draft.placeholder(suffix)
        ref = "${" + name + "}"
        if secret:
            draft.secrets[name] = secret
    auth: dict[str, Any] = {"type": kind, key: ref}
    if kind == "api_key":
        auth["in"] = (
            one(form, "api_key_in", "header") if one(form, "api_key_in") in ("header", "query") else "header"
        )
        auth["name"] = one(form, "api_key_name") or str(old.get("name") or "X-API-Key")
    if kind == "basic":
        auth["username"] = one(form, "username") or str(old.get("username") or "")
    draft.source["auth"] = auth


def apply_request(draft: Draft, form: Form) -> None:
    stream = draft.current()
    if not stream:
        return
    request = stream.setdefault("request", {})
    method = one(form, "method", "GET").upper()
    if method == "GET":
        request.pop("method", None)
    else:
        request["method"] = method
    request["path"] = one(form, "path", str(request.get("path", "")))
    params = parse_pairs(one(form, "params"))
    if params:
        request["params"] = params
    else:
        request.pop("params", None)
    kind = one(form, "paginate_type", "none")
    if kind in PAGINATE_FIELDS:
        if kind == "none":
            stream.pop("paginate", None)
        else:
            paginate: dict[str, Any] = {"type": kind}
            for key in PAGINATE_FIELDS[kind]:
                value = one(form, f"pg_{key}")
                if value:
                    number = _int(value) if key in INT_FIELDS else None
                    paginate[key] = number if number is not None else value
            stream["paginate"] = paginate
    limits = {k: _int(one(form, k)) for k in ("max_pages", "max_requests")}
    limits = {k: v for k, v in limits.items() if v is not None}
    if limits:
        stream["limits"] = limits
    else:
        stream.pop("limits", None)


def apply_records(draft: Draft, form: Form) -> None:
    stream = draft.current()
    if not stream:
        return
    selector = one(form, "records")
    if selector:
        stream["records"] = selector
    else:
        stream.pop("records", None)


def apply_keys(draft: Draft, form: Form) -> None:
    stream = draft.current()
    if not stream:
        return
    keys = [k.strip() for k in one(form, "primary_key").split(",") if k.strip()]
    if keys:
        stream["primary_key"] = keys
    else:
        stream.pop("primary_key", None)
    if one(form, "load", "full") == "incremental":
        inc: dict[str, Any] = {"cursor_field": one(form, "cursor_field")}
        ctype = one(form, "cursor_type", "iso8601")
        if ctype in CURSOR_TYPES and ctype != "iso8601":
            inc["cursor_type"] = ctype
        for key in ("param", "start", "lookback"):
            value = one(form, key)
            if value:
                inc[key] = value
        stream["incremental"] = inc
        stream.pop("full_refresh", None)
    else:
        stream.pop("incremental", None)
        grain = one(form, "grain", "day")
        stream["full_refresh"] = {"grain": grain if grain in GRAINS else "day"}


def _check(form: Form, name: str, value_key: str | None = None) -> dict[str, Any] | None:
    if not one(form, f"chk_{name}"):
        return None
    block: dict[str, Any] = {}
    action = one(form, f"chk_{name}_action")
    if action in CHECK_ACTIONS:
        block["action"] = action
    if value_key:
        raw = one(form, f"chk_{name}_value")
        number = _int(raw) if name == "min_records" else _float(raw)
        if number is None:
            return None
        block[value_key] = number
    return block


def apply_integrity(draft: Draft, form: Form) -> None:
    stream = draft.current()
    if not stream:
        return
    rules: dict[str, str] = {}
    for key in form:
        if key.startswith("pii__"):
            action = one(form, key)
            if action in PII_ACTIONS:
                rules[key.removeprefix("pii__")] = action
    if rules:
        stream.setdefault("pii", {})["fields"] = rules
    elif "pii" in stream:
        stream["pii"].pop("fields", None)
        if not stream["pii"]:
            stream.pop("pii")
    integrity: dict[str, Any] = {}
    for name, value_key in (
        ("reconcile_total", None),
        ("min_records", "value"),
        ("volume_collapse", "min_ratio"),
        ("max_rejected_ratio", "value"),
    ):
        block = _check(form, name, value_key)
        if block is not None:
            integrity[name] = block
    if integrity:
        stream["integrity"] = integrity
    else:
        stream.pop("integrity", None)


def apply_schedule(draft: Draft, form: Form) -> None:
    kind = one(form, "schedule_kind", "none")
    presets: dict[str, str] = {str(k): str(v) for k, v in ui_settings()["schedule_presets"].items()}
    if kind == "none":
        draft.schedule = ""
    elif kind == "custom":
        draft.schedule = one(form, "cron")
    elif kind in presets:
        draft.schedule = presets[kind]


def apply_review(draft: Draft, form: Form) -> None:
    text = one(form, "yaml")
    if not text:
        return
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        draft.yaml_error = f"YAML error: {exc}"
        return
    if not isinstance(data, dict):
        draft.yaml_error = "the spec must be a mapping"
        return
    draft.yaml_error = None
    draft.spec = data


APPLY = {
    "auth": apply_auth,
    "request": apply_request,
    "records": apply_records,
    "keys": apply_keys,
    "integrity": apply_integrity,
    "schedule": apply_schedule,
    "review": apply_review,
}


def apply(draft: Draft, step: str, form: Form) -> None:
    chosen = one(form, "stream")
    if chosen and chosen in draft.streams:
        draft.stream = chosen
    handler = APPLY.get(step)
    if handler is not None:
        handler(draft, form)


# ------------------------------------------------------------------ engine on the draft


def base_project(root: Path, profile: str | None) -> tuple[LoadedProject | None, list[Issue]]:
    """The project the draft will join (None when there is no valid project file yet)."""
    if not (root / PROJECT_FILE).exists():
        return None, [Issue(f"no {PROJECT_FILE} yet: Save creates one", severity="warning")]
    try:
        return load_project(root, profile), []
    except ConfigError as exc:
        return None, exc.issues


def check(draft: Draft, root: Path, profile: str | None) -> tuple[LoadedProject | None, list[Issue]]:
    """Validate the draft with the real loader; returns a project containing only the draft source."""
    base, issues = base_project(root, profile)
    if base is not None:
        values, origins = base.values, base.origins
    else:
        bare = {"spec_version": m.SPEC_VERSION, "name": safe_name(root.name, "project")}
        values, origins = layered_merge([("defaults", builtin_defaults()["project"]), ("new project", bare)])
    with tempfile.TemporaryDirectory(prefix="due-ui-") as tmp:
        path = Path(tmp) / f"{draft.name or 'draft'}.yaml"
        path.write_text(draft.text(), encoding="utf-8")
        src, src_issues = load_source(path, project=values, project_origins=origins, root=root)
    src_issues = [replace(i, file=None) for i in src_issues]  # the temp path means nothing to the user
    issues = [i for i in issues if i.severity != "error"] + src_issues
    if src is None:
        return None, issues
    if base is not None:
        return replace(base, sources={src.spec.name: src}), issues
    project = m.Project.model_validate(values)
    return LoadedProject(root, "", project, origins, {src.spec.name: src}, [], values), issues


def learn(draft: Draft, records: list[dict[str, Any]], detectors: tuple[str, ...]) -> None:
    """Refresh key / cursor / PII suggestions for the current stream from preview records."""
    stats = field_stats(records)
    cursor = suggest_cursor(stats)
    draft.suggestions[draft.stream] = {
        "primary_key": suggest_primary_key(stats),
        "cursor": list(cursor) if cursor else None,
        "pii": suggest_pii(stats, detectors),
        "fields": sorted(stats),
    }


def detectors_of(project: LoadedProject | None) -> tuple[str, ...]:
    if project is not None and project.project.pii.detect:
        return tuple(project.project.pii.detect)
    return tuple(builtin_defaults()["project"]["pii"]["detect"])


def issue_text(issue: Issue) -> str:
    where = issue.dotted or (issue.file.name if issue.file else "")
    line = f" (line {issue.line})" if issue.line else ""
    return f"{where}{line}: {issue.message}" if where else issue.message


def error_lines(exc: BaseException) -> list[str]:
    if isinstance(exc, ConfigError):
        return [issue_text(i) for i in exc.issues]
    if isinstance(exc, DueError):
        return [str(exc)]
    return [f"{type(exc).__name__}: {exc}"]
