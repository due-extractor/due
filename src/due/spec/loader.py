"""Load a project (or a single source file) into effective, validated specs.

Layering (ADR-011), lowest first:
  defaults.yaml → due_project.yaml → profile → source file (source / defaults) → stream → DUE__* env
Every leaf value records the layer it came from, for `due config show`.
"""

from __future__ import annotations

import difflib
import os
import re
import types
import typing
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from due.errors import ConfigError, Issue
from due.secrets import find_refs
from due.secrets.refs import REF_RE
from due.spec import models as m
from due.spec.merge import Origins, deep_merge, layered_merge
from due.spec.templating import TemplateEngine
from due.spec.yamlio import YamlDoc, load_file, load_plain

PROJECT_FILE = "due_project.yaml"
ENV_PREFIX = "DUE__"  # e.g. DUE__RUN__MAX_CONCURRENCY=4 overrides run.max_concurrency
PROFILE_ENV = "DUE_PROFILE"
_DEFAULTS_PATH = Path(__file__).resolve().parent.parent / "defaults.yaml"
_PROFILE_FORBIDDEN = {"spec_version", "name", "profiles", "default_profile", "sources", "params"}
_INTEGRITY_CHECKS = ("reconcile_total", "min_records", "volume_collapse", "max_rejected_ratio")
_TEMPLATED_KEYS = ("request", "graphql", "soap", "steps", "incremental")
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")  # same rule as models.Name
_NAME_PATTERN = _NAME_RE.pattern


@lru_cache(maxsize=1)
def builtin_defaults() -> dict[str, Any]:
    data = load_plain(_DEFAULTS_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


# ------------------------------------------------------------------ results


@dataclass(frozen=True)
class EffectiveStream:
    name: str
    spec: m.Stream
    origins: Origins
    values: dict[str, Any] = field(default_factory=dict)  # merged, pre-validation (for config show)


@dataclass(frozen=True)
class EffectiveSource:
    path: Path
    spec: m.Source
    streams: dict[str, EffectiveStream]
    origins: Origins
    values: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class LoadedProject:
    root: Path
    profile: str
    project: m.Project
    origins: Origins
    sources: dict[str, EffectiveSource]
    warnings: list[Issue] = field(default_factory=list)
    values: dict[str, Any] = field(default_factory=dict)


# ------------------------------------------------------------------ helpers


def env_overrides(env: Mapping[str, str]) -> dict[str, Any]:
    """`DUE__A__B=value` → {"a": {"b": value}} with YAML-typed values."""
    out: dict[str, Any] = {}
    for key, raw in sorted(env.items()):
        if not key.startswith(ENV_PREFIX) or len(key) == len(ENV_PREFIX):
            continue
        parts = key[len(ENV_PREFIX) :].lower().split("__")
        cur = out
        for part in parts[:-1]:
            cur = cur.setdefault(part, {})
        cur[parts[-1]] = load_plain(raw)
    return out


def _strings(data: Any, path: tuple[str | int, ...] = ()) -> Iterable[tuple[tuple[str | int, ...], str]]:
    if isinstance(data, str):
        yield path, data
    elif isinstance(data, Mapping):
        for k, v in data.items():
            yield from _strings(v, (*path, str(k)))
    elif isinstance(data, list):
        for i, v in enumerate(data):
            yield from _strings(v, (*path, i))


def _unwrap(tp: Any) -> list[Any]:
    """Model classes reachable from an annotation (through Optional/Union/Annotated/containers)."""
    origin = typing.get_origin(tp)
    if origin is typing.Annotated:
        return _unwrap(typing.get_args(tp)[0])
    if origin in (typing.Union, types.UnionType):
        return [c for a in typing.get_args(tp) for c in _unwrap(a)]
    if isinstance(tp, type) and issubclass(tp, BaseModel):
        return [tp]
    return []


def _allowed_keys(model: type[BaseModel], loc: tuple[Any, ...]) -> list[str]:
    """Best-effort: the keys allowed at `loc` (for 'did you mean' suggestions)."""
    candidates: list[type[BaseModel]] = [model]
    for part in loc:
        nxt: list[type[BaseModel]] = []
        for cls in candidates:
            fld = next(
                (f for n, f in cls.model_fields.items() if part in (n, f.alias)),
                None,
            )
            if fld is None:
                continue
            ann = fld.annotation
            if typing.get_origin(ann) in (dict, list):
                ann = typing.get_args(ann)[-1]
            nxt.extend(_unwrap(ann))
        if nxt:
            candidates = nxt
        else:  # discriminator tag or dict key: try to narrow by tag
            tagged = [c for c in candidates if _tag_of(c) == part]
            candidates = tagged or candidates
    return sorted({f.alias or n for c in candidates for n, f in c.model_fields.items()})


def _tag_of(cls: type[BaseModel]) -> str | None:
    fld = cls.model_fields.get("type")
    if fld is not None and typing.get_origin(fld.annotation) is typing.Literal:
        args = typing.get_args(fld.annotation)
        return str(args[0]) if len(args) == 1 else None
    return None


def _clean_loc(loc: tuple[Any, ...], data: Any) -> tuple[str | int, ...]:
    """Drop pydantic's union/discriminator tags that are not real keys in the data."""
    out: list[str | int] = []
    cur = data
    for part in loc:
        if (isinstance(cur, Mapping) and part in cur) or (
            isinstance(cur, list) and isinstance(part, int) and 0 <= part < len(cur)
        ):
            out.append(part)
            cur = cur[part]
        elif isinstance(cur, Mapping) and cur.get("type") == part:
            continue  # discriminator tag of a tagged union
        elif isinstance(part, str) and ("[" in part or part.startswith(("function-", "tagged-"))):
            continue  # pydantic-internal union member label
        else:
            out.append(part)
            cur = None
    return tuple(out)


def _origin_layers(
    project: Mapping[str, Any], origins: Origins, root_key: str
) -> tuple[list[tuple[str, dict[str, Any]]], list[tuple[str, dict[str, Any]]]]:
    """Re-express non-default project values under `root_key` as per-layer partial dicts.

    Returns (project/profile layers, env layers) so env can be applied last (ADR-011 precedence).
    """
    per_layer: dict[str, dict[str, Any]] = {}
    for path, layer in sorted(origins.items()):
        if path[:1] != (root_key,) or layer == "defaults":
            continue
        value: Any = project
        for key in path:
            value = value.get(key) if isinstance(value, Mapping) else None
        cur = per_layer.setdefault(layer, {})
        for key in path[:-1]:
            cur = cur.setdefault(key, {})
        cur[path[-1]] = value
    base = [(n, d) for n, d in per_layer.items() if n != "env"]
    env = [(n, d) for n, d in per_layer.items() if n == "env"]
    return base, env


def _validation_issues(
    exc: ValidationError,
    model: type[BaseModel],
    data: Any,
    doc: YamlDoc | None,
    prefix: tuple[str | int, ...] = (),
) -> list[Issue]:
    issues: list[Issue] = []
    for err in exc.errors(include_url=False):
        loc = _clean_loc(tuple(err["loc"]), data)
        msg = err["msg"].removeprefix("Value error, ")
        if err["type"] == "extra_forbidden":
            bad = str(loc[-1])
            allowed = _allowed_keys(model, loc[:-1])
            close = difflib.get_close_matches(bad, allowed, n=1)
            msg = f"unknown key '{bad}'" + (f"; did you mean '{close[0]}'?" if close else "")
            if allowed:
                msg += f" (allowed: {', '.join(allowed)})"
        elif err["type"] == "missing":
            msg = f"missing required key '{loc[-1]}'" if loc else msg
        elif err["type"] == "string_pattern_mismatch" and err.get("ctx", {}).get("pattern") == _NAME_PATTERN:
            msg = (
                f"{err.get('input')!r} is not a valid name: "
                "use lowercase letters, digits and underscores, starting with a letter"
            )
        elif err["type"] == "union_tag_invalid":
            msg = f"unknown type {err.get('input', {}).get('type')!r}; {msg.split(';')[-1].strip()}"
        full = (*prefix, *loc)
        line = doc.line_of(full) if doc else None
        issues.append(Issue(msg, file=doc.path if doc else None, path=full, line=line))
    return issues


# ------------------------------------------------------------------ project


def _effective_project(
    proj_raw: dict[str, Any], profile: str | None, env: Mapping[str, str]
) -> tuple[dict[str, Any], Origins]:
    shaped = deep_merge(builtin_defaults()["project"], {})
    declared = proj_raw.get("params")
    if isinstance(declared, Mapping):  # per-param defaults for every declared placeholder
        param_defaults = builtin_defaults()["when_present"]["param"]
        shaped["params"] = {name: dict(param_defaults) for name in declared}
    layers: list[tuple[str, Mapping[str, Any] | None]] = [
        ("defaults", shaped),
        ("project", proj_raw),
    ]
    if profile is not None:
        layers.append((f"profile:{profile}", (proj_raw.get("profiles") or {}).get(profile)))
    layers.append(("env", env_overrides(env)))
    return layered_merge(layers)


def _profile_issues(proj_raw: dict[str, Any], doc: YamlDoc) -> list[Issue]:
    issues: list[Issue] = []
    profiles = proj_raw.get("profiles") or {}
    if not isinstance(profiles, Mapping):
        return []
    for pname, overlay in profiles.items():
        for key in overlay or {}:
            if key in _PROFILE_FORBIDDEN:
                path = ("profiles", pname, key)
                issues.append(Issue(f"'{key}' cannot be set per profile", doc.path, path, doc.line_of(path)))
    return issues


def _select_profile(proj_raw: dict[str, Any], requested: str | None, env: Mapping[str, str]) -> str | None:
    profiles = proj_raw.get("profiles") or {}
    name = requested or env.get(PROFILE_ENV) or proj_raw.get("default_profile")
    if name is None:
        name = builtin_defaults()["project"]["default_profile"]
        if name not in profiles:
            return None  # no profiles defined and no explicit choice: run without an overlay
    if profiles and name not in profiles:
        raise ConfigError([Issue(f"profile '{name}' is not defined; available: {', '.join(profiles)}")])
    return name if profiles else None


# ------------------------------------------------------------------ sources & streams


def _request_defaults() -> dict[str, Any]:
    return dict(builtin_defaults()["request"])


def _source_layers(
    src_raw: dict[str, Any], project: dict[str, Any], project_origins: Origins
) -> list[tuple[str, Mapping[str, Any] | None]]:
    d = builtin_defaults()
    user_source = src_raw.get("source") or {}
    probe = deep_merge(d["source"], user_source)
    auth = probe.get("auth") or {}
    auth_type = auth.get("type") if isinstance(auth, Mapping) else None
    shaped: dict[str, Any] = deep_merge(
        d["source"],
        {"auth": d["variants"]["auth"].get(auth_type, {}), "network": d["project"]["network"]},
    )
    if auth_type == "chain" and isinstance(auth.get("steps"), Mapping):
        shaped["auth"]["steps"] = {s: {"request": _request_defaults()} for s in auth["steps"]}
    # network inherits from the effective project; env overrides still win last (ADR-011)
    base_net, env_net = _origin_layers(project, project_origins, "network")
    layers: list[tuple[str, Mapping[str, Any] | None]] = [("defaults", shaped), *base_net]
    layers.append(("source", user_source))
    layers += env_net
    return layers


def _stream_layers(
    name: str,
    stream_raw: dict[str, Any],
    src_raw: dict[str, Any],
    src_eff: dict[str, Any],
    project: dict[str, Any],
    project_origins: Origins,
) -> list[tuple[str, Mapping[str, Any] | None]]:
    d = builtin_defaults()
    src_defaults = src_raw.get("defaults") or {}
    probe = deep_merge(deep_merge(d["stream"], src_defaults), stream_raw)
    wp = d["when_present"]

    shaped: dict[str, Any] = deep_merge(d["stream"], {})
    for block in ("incremental", "deletes", "parent", "graphql", "soap"):
        if probe.get(block) is not None:
            shaped[block] = dict(wp[block])
    incremental = probe.get("incremental") is not None
    if not incremental:
        shaped["full_refresh"] = dict(wp["full_refresh"])
    if probe.get("request") is not None:
        shaped["request"] = _request_defaults()
    steps = probe.get("steps")
    if isinstance(steps, Mapping):
        shaped["steps"] = {}
        for step_name, step in steps.items():
            if isinstance(step, Mapping):
                shaped["steps"][step_name] = {"request": _request_defaults()}
                if step_name == "poll":
                    shaped["steps"][step_name].update(wp["poll"])
    pag = probe.get("paginate") or {}
    if isinstance(pag, Mapping):
        shaped["paginate"] = deep_merge(d["stream"]["paginate"], _paginate_defaults(pag))
    # integrity: mode defaults + per-check defaults for checks the user wrote + auto-reconcile
    integ: dict[str, Any] = deep_merge(d["integrity"]["incremental" if incremental else "full_refresh"], {})
    user_integ = probe.get("integrity") or {}
    if isinstance(user_integ, Mapping):
        for check in _INTEGRITY_CHECKS:
            if user_integ.get(check) is not None:
                integ[check] = deep_merge(wp[check], integ.get(check) or {})
    total_path = pag.get("total_path") or pag.get("total_pages_path") if isinstance(pag, Mapping) else None
    if total_path and "reconcile_total" not in user_integ:
        integ["reconcile_total"] = dict(wp["reconcile_total"])
    shaped["integrity"] = integ
    # destination & limits cascade from project → source → stream
    shaped["destination"] = dict(d["project"]["destination"])
    shaped["limits"] = dict(src_eff["limits"])

    base_dest, env_dest = _origin_layers(project, project_origins, "destination")
    layers: list[tuple[str, Mapping[str, Any] | None]] = [("defaults", shaped), *base_dest]
    layers.append(("source", {"destination": src_eff.get("destination") or {}}))
    layers.append(("source.defaults", src_defaults))
    layers.append((f"stream:{name}", stream_raw))
    layers += env_dest
    return layers


def _paginate_defaults(pag: Mapping[str, Any]) -> dict[str, Any]:
    variants = builtin_defaults()["variants"]["paginate"]
    out = dict(variants.get(pag.get("type"), {}))
    inner = pag.get("inner")
    if isinstance(inner, Mapping):
        out["inner"] = _paginate_defaults(inner)
    return out


# ------------------------------------------------------------------ static checks


def _template_issues(stream_raw: dict[str, Any], doc: YamlDoc, prefix: tuple[str | int, ...]) -> list[Issue]:
    engine = TemplateEngine()
    issues: list[Issue] = []
    for key in _TEMPLATED_KEYS:
        for path, text in _strings(stream_raw.get(key), (key,)):
            if engine.is_template(text):
                for problem in engine.check(text):
                    full = (*prefix, *path)
                    issues.append(Issue(problem, doc.path, full, doc.line_of(full)))
    return issues


def _secret_syntax_issues(doc: YamlDoc) -> list[Issue]:
    issues: list[Issue] = []
    for path, text in _strings(doc.data):
        if REF_RE.search(text):
            try:
                find_refs(text)
            except Exception as exc:
                issues.append(Issue(str(exc), doc.path, path, doc.line_of(path)))
    return issues


def _hook_issues(doc: YamlDoc, root: Path | None) -> list[Issue]:
    issues: list[Issue] = []
    for path, text in _strings(doc.data):
        if path and path[-1] == "hook" and isinstance(text, str) and ":" in text:
            module = text.split(":", 1)[0]
            if root is not None and module.split(".")[0] == "hooks":
                file = root.joinpath(*module.split(".")).with_suffix(".py")
                if not file.exists():
                    issues.append(Issue(f"hook module not found: {file}", doc.path, path, doc.line_of(path)))
    return issues


def _stream_graph_issues(streams: Mapping[str, m.Stream], doc: YamlDoc) -> list[Issue]:
    issues: list[Issue] = []
    names = set(streams)
    for name, stream in streams.items():
        refs = [
            ("parent", stream.parent.stream if stream.parent else None),
            ("matrix_from", stream.matrix_from.stream if stream.matrix_from else None),
        ]
        for key, target in refs:
            if target is None:
                continue
            path = ("streams", name, key, "stream")
            if target == name:
                issues.append(
                    Issue(f"stream cannot reference itself in '{key}'", doc.path, path, doc.line_of(path))
                )
            elif target not in names:
                issues.append(
                    Issue(
                        f"unknown stream '{target}' (streams: {', '.join(sorted(names))})",
                        doc.path,
                        path,
                        doc.line_of(path),
                    )
                )
    # parent cycles
    for start in streams:
        seen: set[str] = set()
        cur = start
        while cur in streams and (p := streams[cur].parent) is not None:
            if p.stream in seen or p.stream == start:
                cycle_path = ("streams", start, "parent")
                issues.append(
                    Issue("parent chain forms a cycle", doc.path, cycle_path, doc.line_of(cycle_path))
                )
                break
            seen.add(cur)
            cur = p.stream
    return issues


# ------------------------------------------------------------------ public API


def load_source(
    path: Path,
    *,
    project: dict[str, Any] | None = None,
    project_origins: Origins | None = None,
    root: Path | None = None,
    allow_literal_secrets: bool = False,
) -> tuple[EffectiveSource | None, list[Issue]]:
    """Load one source file against an effective project (defaults-only when None)."""
    try:
        doc = load_file(path)
    except ConfigError as exc:
        return None, exc.issues
    if project is None:
        project, project_origins = layered_merge([("defaults", builtin_defaults()["project"])])
    project_origins = project_origins or {}
    raw = doc.data
    ctx = {"allow_literal_secrets": allow_literal_secrets}
    issues = _secret_syntax_issues(doc) + _hook_issues(doc, root)

    if raw.get("spec_version") != m.SPEC_VERSION:
        issues.append(
            Issue(
                f"spec_version must be {m.SPEC_VERSION}",
                doc.path,
                ("spec_version",),
                doc.line_of(("spec_version",)),
            )
        )
    extra_top = sorted(set(raw) - {"spec_version", "source", "defaults", "streams"})
    for key in extra_top:
        close = difflib.get_close_matches(key, ["spec_version", "source", "defaults", "streams"], n=1)
        hint = f"; did you mean '{close[0]}'?" if close else ""
        issues.append(Issue(f"unknown key '{key}'{hint}", doc.path, (key,), doc.line_of((key,))))
    streams_raw = raw.get("streams")
    if not isinstance(streams_raw, Mapping) or not streams_raw:
        issues.append(
            Issue(
                "at least one stream is required under 'streams'",
                doc.path,
                ("streams",),
                doc.line_of(("streams",)),
            )
        )
        streams_raw = {}

    src_eff, src_origins = layered_merge(_source_layers(raw, project, project_origins))
    try:
        source_spec = m.Source.model_validate(src_eff, context=ctx)
    except ValidationError as exc:
        issues += _validation_issues(exc, m.Source, raw.get("source") or {}, doc, ("source",))
        source_spec = None

    streams: dict[str, EffectiveStream] = {}
    for sname, sraw in streams_raw.items():
        prefix: tuple[str | int, ...] = ("streams", str(sname))
        if not _NAME_RE.match(str(sname)):
            issues.append(
                Issue(
                    f"invalid stream name '{sname}': use lowercase letters, digits and "
                    "underscores, starting with a letter",
                    doc.path,
                    prefix,
                    doc.line_of(prefix),
                )
            )
            continue
        if not isinstance(sraw, Mapping):
            issues.append(Issue("stream must be a mapping", doc.path, prefix, doc.line_of(prefix)))
            continue
        issues += _template_issues(dict(sraw), doc, prefix)
        eff, origins = layered_merge(
            _stream_layers(str(sname), dict(sraw), raw, src_eff, project, project_origins)
        )
        try:
            spec = m.Stream.model_validate(eff, context=ctx)
            streams[str(sname)] = EffectiveStream(str(sname), spec, origins, eff)
        except ValidationError as exc:
            issues += _validation_issues(exc, m.Stream, dict(sraw), doc, prefix)
    issues += _stream_graph_issues({k: v.spec for k, v in streams.items()}, doc)
    if source_spec is not None and source_spec.retry.on_poison_page == "skip":  # LLD §6
        for sname, es in streams.items():
            if not m.poison_skippable(es.spec.paginate):
                where: tuple[str | int, ...] = ("streams", sname, "paginate")
                issues.append(
                    Issue(
                        f"retry.on_poison_page 'skip' can't step over a page with '{es.spec.paginate.type}' "
                        "paging (its next request comes from the page itself); use none, page_number, "
                        "offset_limit or time_window, or on_poison_page 'fail'",
                        doc.path,
                        where,
                        doc.line_of(where) or doc.line_of(("streams", sname)),
                    )
                )
    if source_spec is None or any(i.severity == "error" for i in issues):
        return None, issues
    return EffectiveSource(path, source_spec, streams, src_origins, src_eff), issues


def load_project(
    root: Path | str = ".",
    profile: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    allow_literal_secrets: bool = False,
) -> LoadedProject:
    """Load and validate a project for one profile. Raises ConfigError listing every problem."""
    env = os.environ if env is None else env
    root = Path(root).resolve()
    proj_file = root / PROJECT_FILE
    if not proj_file.exists():
        raise ConfigError([Issue(f"no {PROJECT_FILE} found in {root}", file=proj_file)])
    doc = load_file(proj_file)
    raw = doc.data
    issues = _secret_syntax_issues(doc) + _profile_issues(raw, doc)
    selected = _select_profile(raw, profile, env)
    eff, origins = _effective_project(raw, selected, env)
    project: m.Project | None
    try:
        project = m.Project.model_validate(eff, context={"allow_literal_secrets": allow_literal_secrets})
    except ValidationError as exc:
        project = None
        loc_data = deep_merge(raw, (raw.get("profiles") or {}).get(selected) or {}) if selected else raw
        issues += _validation_issues(exc, m.Project, loc_data, doc)

    sources: dict[str, EffectiveSource] = {}
    patterns = [eff.get("sources")] if isinstance(eff.get("sources"), str) else list(eff.get("sources") or [])
    files = sorted({p for pat in patterns for p in root.glob(str(pat)) if p.is_file()})
    warnings: list[Issue] = []
    if not files:
        warnings.append(
            Issue(
                f"no source files match {patterns}",
                proj_file,
                ("sources",),
                doc.line_of(("sources",)),
                severity="warning",
            )
        )
    for file in files:
        src, src_issues = load_source(
            file, project=eff, project_origins=origins, root=root, allow_literal_secrets=allow_literal_secrets
        )
        issues += src_issues
        if src is not None:
            if src.spec.name in sources:
                issues.append(
                    Issue(
                        f"duplicate source name '{src.spec.name}' (also in "
                        f"{sources[src.spec.name].path.name})",
                        file,
                        ("source", "name"),
                    )
                )
            sources[src.spec.name] = src
    errors = [i for i in issues if i.severity == "error"]
    if errors or project is None:
        raise ConfigError(issues + warnings)
    return LoadedProject(root, selected or "", project, origins, sources, warnings + issues, eff)
