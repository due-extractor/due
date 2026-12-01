"""Field catalog: tags every spec field `*` mandatory, optional (with default) or conditional `*`.

Single source for the field reference (SPEC_V1_FIELDS.md), `due spec fields`, the editor JSON
Schema (`due spec schema`), and later the UI markers and `due init` templates (Change 7).

"Mandatory" = the model requires it AND no `defaults.yaml` value supplies it AND it is not inside
an optional block. That is what a user must actually write.
"""

from __future__ import annotations

import json
import types
import typing
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Literal

from annotated_types import Ge, Gt, Le, Lt, MaxLen, MinLen
from pydantic import BaseModel, BeforeValidator, StringConstraints
from pydantic.fields import FieldInfo

from due.spec import models as m
from due.spec.loader import builtin_defaults
from due.units import format_duration, parse_duration, parse_size

Tag = Literal["mandatory", "optional", "conditional"]
Kind = Literal["project", "source", "stream"]
KINDS: tuple[Kind, ...] = ("project", "source", "stream")
STREAM = "streams.<name>"

# Structural rules that the type system cannot express (mirrors Stream._consistency).
_CONDITIONAL: dict[str, str] = {
    f"{STREAM}.request": "when type is rest or file",
    f"{STREAM}.graphql": "when type: graphql",
    f"{STREAM}.soap": "when type: soap",
    f"{STREAM}.steps": "when type: report",
    f"{STREAM}.primary_key": "when deletes is set",
}
# Variant groups → defaults.yaml `variants` section.
_VARIANT_GROUPS = {"auth": "auth", "paginate": "paginate", "inner": "paginate"}


@dataclass(frozen=True)
class FieldEntry:
    kind: Kind
    path: str
    tag: Tag
    condition: str | None
    type: str
    has_default: bool
    default: Any
    rule: str | None
    secret: bool
    description: str
    model: str
    key: str

    @property
    def req(self) -> str:
        if self.tag == "mandatory":
            return "*"
        if self.tag == "conditional":
            return f"* {self.condition}"
        return "optional"

    @property
    def default_text(self) -> str:
        return render_value(self.default) if self.has_default else ""


# ---------------------------------------------------------------- rendering helpers


def render_value(value: Any) -> str:
    if value is None:
        return "null (off)"
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, timedelta):
        return format_duration(value)
    if isinstance(value, str):
        return f'"{value}"' if value == "" else value
    if isinstance(value, list | dict):
        return json.dumps(value, default=str) if value else ("[]" if isinstance(value, list) else "{}")
    return str(value)


def _validators(metadata: list[Any]) -> set[Any]:
    return {getattr(x, "func", None) for x in metadata}


def _unwrap(ann: Any) -> tuple[Any, list[Any], bool]:
    """Strip Annotated/Optional → (core type, metadata, nullable)."""
    metadata: list[Any] = []
    nullable = False
    while True:
        origin = typing.get_origin(ann)
        if origin is typing.Annotated:
            args = typing.get_args(ann)
            ann, metadata = args[0], metadata + list(args[1:])
            continue
        if origin in (typing.Union, types.UnionType):
            members = [a for a in typing.get_args(ann) if a is not type(None)]
            nullable = nullable or len(members) < len(typing.get_args(ann))
            if len(members) == 1:
                ann = members[0]
                continue
        return ann, metadata, nullable


def _variants(ann: Any) -> list[type[BaseModel]]:
    core, _, _ = _unwrap(ann)
    if typing.get_origin(core) in (typing.Union, types.UnionType):
        return [a for a in typing.get_args(core) if isinstance(a, type) and issubclass(a, BaseModel)]
    return []


def _tag_of(cls: type[BaseModel]) -> str:
    fld = cls.model_fields["type"]
    return str(typing.get_args(fld.annotation)[0])


def type_text(ann: Any, metadata: list[Any] | None = None) -> str:
    core, meta, _ = _unwrap(ann)
    meta = (metadata or []) + meta
    funcs = _validators(meta)
    if parse_duration in funcs:
        return "duration"
    if parse_size in funcs:
        return "size"
    origin = typing.get_origin(core)
    if origin is Literal:
        return "one of"
    if origin is list:
        (item,) = typing.get_args(core)
        return f"list of {type_text(item)}"
    if origin is dict:
        _, value = typing.get_args(core)
        return f"mapping → {type_text(value)}"
    if origin in (typing.Union, types.UnionType):
        variants = _variants(core)
        if variants:
            return "block (by type)"
        parts = []
        for arg in typing.get_args(core):
            arg_core = _unwrap(arg)[0]
            if typing.get_origin(arg_core) is Literal:  # e.g. integer or auto
                parts.append(" or ".join(str(v) for v in typing.get_args(arg_core)))
            else:
                parts.append(type_text(arg))
        return " or ".join(parts)
    if isinstance(core, type) and issubclass(core, BaseModel):
        return "block"
    names = {
        str: "string",
        int: "integer",
        float: "number",
        bool: "boolean",
        datetime: "timestamp",
        date: "date",
    }
    return names.get(core, "any") if isinstance(core, type) or core is Any else str(core)


def rule_text(field: FieldInfo) -> str | None:
    core, meta, _ = _unwrap(field.annotation)
    meta = list(field.metadata) + meta
    parts: list[str] = []
    if typing.get_origin(core) is Literal:
        parts.append(" | ".join(str(a) for a in typing.get_args(core)))
    elif typing.get_origin(core) is list:
        item_core, _, _ = _unwrap(typing.get_args(core)[0])
        if typing.get_origin(item_core) is Literal:
            parts.append("items: " + " | ".join(str(a) for a in typing.get_args(item_core)))
    for item in meta:
        if isinstance(item, Ge):
            parts.append(f">= {item.ge}")
        elif isinstance(item, Gt):
            parts.append(f"> {item.gt}")
        elif isinstance(item, Le):
            parts.append(f"<= {item.le}")
        elif isinstance(item, Lt):
            parts.append(f"< {item.lt}")
        elif isinstance(item, MinLen):
            parts.append(
                f"min {item.min_length} item(s)"
                if typing.get_origin(core)
                else f"min length {item.min_length}"
            )
        elif isinstance(item, MaxLen):
            parts.append(f"max length {item.max_length}")
        elif isinstance(item, StringConstraints) and item.pattern:
            parts.append(f"pattern {item.pattern}")
        elif isinstance(item, BeforeValidator):
            continue
    funcs = _validators(meta)
    if any(getattr(f, "__name__", "") == "_check_hook" for f in funcs if f):
        parts.append("module.path:function")
    if m.is_secret_annotation(meta):
        parts.append("${…} reference")
    return "; ".join(parts) or None


# ---------------------------------------------------------------- walking


def _class_defaults() -> dict[type[BaseModel], Mapping[str, Any]]:
    d = builtin_defaults()
    wp = d["when_present"]
    stream = {**d["stream"], "destination": d["project"]["destination"], "limits": d["source"]["limits"]}
    source = {**d["source"], "network": d["project"]["network"]}
    return {
        m.Project: d["project"],
        m.Source: source,
        m.Stream: stream,
        m.Request: d["request"],
        m.Incremental: wp["incremental"],
        m.FullRefresh: wp["full_refresh"],
        m.Deletes: wp["deletes"],
        m.Parent: wp["parent"],
        m.GraphQL: wp["graphql"],
        m.Soap: wp["soap"],
        m.PollStep: wp["poll"],
        m.ReconcileTotal: wp["reconcile_total"],
        m.MinRecords: wp["min_records"],
        m.VolumeCollapse: wp["volume_collapse"],
        m.MaxRejectedRatio: wp["max_rejected_ratio"],
        m.Param: wp["param"],
        m.Network: d["project"]["network"],
        m.Destination: d["project"]["destination"],
    }


def _join(*conds: str | None) -> str | None:
    parts = [c for c in conds if c]
    return " and ".join(parts) if parts else None


def _walk(
    cls: type[BaseModel],
    prefix: str,
    defaults: Mapping[str, Any] | None,
    condition: str | None,
    kind: Kind,
    stack: tuple[type[BaseModel], ...],
    skip: frozenset[str] = frozenset(),
) -> Iterator[FieldEntry]:
    class_defaults = _class_defaults()
    if defaults is None:
        defaults = class_defaults.get(cls)
    for name, fld in cls.model_fields.items():
        key = fld.alias or name
        if key in skip:
            continue
        path = f"{prefix}.{key}" if prefix else key
        has_dflt = isinstance(defaults, Mapping) and key in defaults
        dflt = defaults[key] if has_dflt and isinstance(defaults, Mapping) else None
        required = fld.is_required()
        extra_cond = _CONDITIONAL.get(path)
        if required and not has_dflt:
            tag: Tag = "conditional" if (condition or extra_cond) else "mandatory"
        elif extra_cond and (not has_dflt or dflt is None):  # sibling-dependent rule, no real default
            tag = "conditional"
        else:
            tag = "optional"
        if not has_dflt and not required:
            has_dflt, dflt = True, fld.default if fld.default is not None else None
            if callable(fld.default_factory):  # e.g. XmlOptions.inherit_attributes
                dflt = fld.default_factory()  # type: ignore[call-arg]
        core, meta, _ = _unwrap(fld.annotation)
        variants = _variants(fld.annotation)
        yield FieldEntry(
            kind=kind,
            path=path,
            tag=tag,
            condition=_join(condition, extra_cond) if tag == "conditional" else None,
            type=type_text(fld.annotation, list(fld.metadata)),
            has_default=has_dflt and tag != "mandatory",
            default=dflt if not isinstance(dflt, Mapping) or not dflt else "(block)",
            rule=rule_text(fld),
            secret=m.is_secret_annotation(list(fld.metadata) + meta),
            description=fld.description or "",
            model=cls.__name__,
            key=key,
        )
        child_cond = condition
        if tag == "optional" and dflt is None:  # block is off unless the user writes it
            child_cond = _join(condition, f"when {path.rsplit('.', 1)[-1]} is set")
        elif tag == "conditional":
            child_cond = _join(condition, extra_cond)
        child_defaults = dflt if isinstance(dflt, Mapping) else None
        if variants:
            yield from _walk_variants(fld, key, path, variants, child_defaults, child_cond, kind, stack)
            continue
        origin = typing.get_origin(core)
        if origin is dict:
            core = typing.get_args(core)[1]
            path_child = f"{path}.<name>"
            child_cond = _join(child_cond, f"for each {key} entry")
            variants = _variants(core)
            if variants:
                yield from _walk_variants(fld, key, path_child, variants, None, child_cond, kind, stack)
                continue
            core, _, _ = _unwrap(core)
            child_defaults = None
        elif origin is list:
            core, _, _ = _unwrap(typing.get_args(core)[0])
            path_child = f"{path}[]"
            child_cond = _join(child_cond, f"for each {key} entry")
            child_defaults = None
        else:
            path_child = path
        if isinstance(core, type) and issubclass(core, BaseModel) and core not in stack:
            yield from _walk(core, path_child, child_defaults, child_cond, kind, (*stack, core))


def _walk_variants(
    fld: FieldInfo,
    key: str,
    path: str,
    variants: list[type[BaseModel]],
    defaults: Mapping[str, Any] | None,
    condition: str | None,
    kind: Kind,
    stack: tuple[type[BaseModel], ...],
) -> Iterator[FieldEntry]:
    tags = [_tag_of(v) for v in variants]
    type_default = defaults.get("type") if isinstance(defaults, Mapping) else None
    yield FieldEntry(
        kind=kind,
        path=f"{path}.type",
        tag="optional" if type_default else ("conditional" if condition else "mandatory"),
        condition=condition if not type_default and condition else None,
        type="one of",
        has_default=type_default is not None,
        default=type_default,
        rule=" | ".join(tags),
        secret=False,
        description=f"Selects the {key} variant; each variant has its own fields below.",
        model=variants[0].__name__,
        key="type",
    )
    group = _VARIANT_GROUPS.get(key)
    variant_defaults = builtin_defaults()["variants"].get(group, {}) if group else {}
    for cls, tag in zip(variants, tags, strict=True):
        if cls in stack:
            continue
        yield from _walk(
            cls,
            f"{path}[{tag}]",
            variant_defaults.get(tag, {}),
            _join(condition, f"when {key}.type: {tag}"),
            kind,
            (*stack, cls),
            skip=frozenset({"type"}),
        )


def catalog(kind: Kind | None = None) -> list[FieldEntry]:
    """All field entries (optionally of one kind), in spec order."""
    entries: list[FieldEntry] = []
    if kind in (None, "project"):
        entries += list(_walk(m.Project, "", None, None, "project", (m.Project,)))
    if kind in (None, "source"):
        entries.append(_top("source", "spec_version", "Spec format version.", "1"))
        entries += list(_walk(m.Source, "source", None, None, "source", (m.Source,)))
        entries.append(
            FieldEntry(
                "source",
                "defaults",
                "optional",
                None,
                "block",
                True,
                None,
                None,
                False,
                "Stream settings shared by every stream of this source.",
                "SourceFile",
                "defaults",
            )
        )
        entries.append(_top("source", "streams", "Datasets extracted from this source (at least one).", None))
    if kind in (None, "stream"):
        entries += list(_walk(m.Stream, STREAM, None, None, "stream", (m.Stream,)))
    return entries


def _top(kind: Kind, key: str, description: str, rule: str | None) -> FieldEntry:
    return FieldEntry(
        kind,
        key,
        "mandatory",
        None,
        "integer" if key == "spec_version" else "mapping",
        False,
        None,
        rule,
        False,
        description,
        "SourceFile",
        key,
    )


def find(path_prefix: str, kind: Kind | None = None) -> list[FieldEntry]:
    """Entries whose path starts with `path_prefix` (`*` and `<name>` segments are interchangeable)."""
    want = path_prefix.replace("*", "<name>")
    return [
        e
        for e in catalog(kind)
        if e.path == want or e.path.startswith(want + ".") or e.path.startswith(want + "[")
    ]


# ---------------------------------------------------------------- outputs


def render_markdown(entries: list[FieldEntry] | None = None) -> str:
    entries = catalog() if entries is None else entries
    titles = {
        "project": "Project file (`due_project.yaml`)",
        "source": "Source file (`sources/<name>.yaml`)",
        "stream": "Stream (`streams.<name>` in a source file)",
    }
    out = [
        "# DUE Spec v1: field reference (generated)",
        "",
        "<sub>DUE · by Abhishek Manjunatha</sub>",
        "",
        "> Generated from the models and `defaults.yaml` (`python tools/gen_field_reference.py`).",
        "> **Do not edit by hand.** Browse interactively with `due spec fields [path]`.",
        "> Legend: `*` mandatory · `* when …` / `* for each …` conditional (mandatory in that context) ·",
        "> optional (default shown). Fields under a map or list (e.g. `alerts.rules[]`) apply to each entry.",
        "> Secret fields only accept `${…}` references.",
        "",
    ]
    for kind in KINDS:
        rows = [e for e in entries if e.kind == kind]
        if not rows:
            continue
        mand = sum(1 for e in rows if e.tag == "mandatory")
        out += [
            f"## {titles[kind]}",
            "",
            f"{len(rows)} fields · {mand} mandatory",
            "",
            "| Field | Req | Type | Default | Rules | Description |",
            "|---|---|---|---|---|---|",
        ]
        for e in rows:
            req = {"mandatory": "**\\***", "optional": "optional"}.get(e.tag, f"**\\*** {e.condition}")
            secret = " 🔒" if e.secret else ""
            cells = [
                f"`{e.path}`",
                req,
                _md(e.type),
                _md(e.default_text),
                _md(e.rule or ""),
                _md(e.description) + secret,
            ]
            out.append("| " + " | ".join(cells) + " |")
        out.append("")
    return "\n".join(out)


def _md(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def json_schema(kind: Literal["project", "source"]) -> dict[str, Any]:
    """Editor JSON Schema whose `required` lists contain only truly mandatory fields."""
    root: type[BaseModel] = m.Project if kind == "project" else m.SourceFile
    schema = root.model_json_schema(by_alias=True, mode="validation")
    by_key: dict[tuple[str, str], list[FieldEntry]] = {}
    for e in catalog():
        by_key.setdefault((e.model, e.key), []).append(e)

    def required_in_object(name: str, key: str) -> bool:
        """Required once the enclosing object exists: no default and no sibling-dependent rule.

        e.g. BearerAuth.token and Incremental.cursor_field are required inside their objects,
        while Stream.primary_key (only needed when `deletes` is set) is not.
        """
        entries = by_key.get((name, key))
        if not entries:
            return True
        return all(e.tag != "optional" and not e.has_default and e.path not in _CONDITIONAL for e in entries)

    def fix(name: str, node: dict[str, Any]) -> None:
        if "required" not in node:
            return
        is_variant = "const" in node.get("properties", {}).get("type", {})  # discriminated union member
        keep = [k for k in node["required"] if (k == "type" and is_variant) or required_in_object(name, k)]
        if keep:
            node["required"] = keep
        else:
            node.pop("required")

    for name, node in schema.get("$defs", {}).items():
        fix(name, node)
    fix(root.__name__, schema)
    schema["title"] = f"DUE spec v1 · {kind} file"
    schema["$schema"] = (
        "https://json-schema.org/draft/2020-12/schema"  # due: allow-literal — schema dialect id
    )
    return schema
