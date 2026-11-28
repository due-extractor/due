"""Sample analysis shared by `due init` and `due discover`: where the records are, which field is
the key or the cursor, how the API paginates, and which fields look like PII.

Everything here is a *suggestion* printed for a human to confirm; nothing is applied silently.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from due.integrity.pii import detect
from due.spec.loader import builtin_defaults


def _settings() -> dict[str, Any]:
    devx: dict[str, Any] = builtin_defaults()["internal"]["devx"]
    return devx


# ---------------------------------------------------------------- records


def find_records(body: Any) -> tuple[str, list[dict[str, Any]]]:
    """(records selector, records). "$" when the body itself is the list."""
    if isinstance(body, list):
        return "$", [r for r in body if isinstance(r, dict)]
    if not isinstance(body, Mapping):
        return "$", []
    for key in builtin_defaults()["internal"]["extract"]["auto_record_keys"]:
        value = body.get(key)
        if isinstance(value, list) and any(isinstance(v, dict) for v in value):
            return key, [r for r in value if isinstance(r, dict)]
    best: tuple[str, list[dict[str, Any]]] = ("", [])
    for key, value in body.items():  # the largest list of objects, at the top or one level down
        candidates = [(key, value)]
        if isinstance(value, Mapping):
            candidates += [(f"{key}.{k}", v) for k, v in value.items()]
        for path, v in candidates:
            if isinstance(v, list) and len(v) > len(best[1]) and all(isinstance(x, dict) for x in v):
                best = (path, v)
    if best[0]:
        return best
    return "$", [dict(body)]  # a single object (e.g. a detail endpoint or a report)


# ---------------------------------------------------------------- fields


@dataclass
class FieldStat:
    path: str
    types: set[str] = field(default_factory=set)
    present: int = 0
    nulls: int = 0
    values: list[Any] = field(default_factory=list)

    def unique(self) -> bool:
        hashable = [v for v in self.values if not isinstance(v, (dict, list))]
        return len(hashable) == len(self.values) and len(set(map(repr, hashable))) == len(hashable)


def _type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "string"
    return "array" if isinstance(value, list) else "object"


def field_stats(records: Iterable[Mapping[str, Any]], max_depth: int | None = None) -> dict[str, FieldStat]:
    depth_cap = int(max_depth if max_depth is not None else _settings()["field_depth"])
    stats: dict[str, FieldStat] = {}

    def walk(node: Mapping[str, Any], prefix: str, depth: int) -> None:
        for key, value in node.items():
            path = f"{prefix}{key}"
            stat = stats.setdefault(path, FieldStat(path))
            stat.present += 1
            stat.types.add(_type(value))
            if value is None:
                stat.nulls += 1
            else:
                stat.values.append(value)
            if isinstance(value, Mapping) and depth < depth_cap:
                walk(value, path + ".", depth + 1)

    total = 0
    for record in records:
        total += 1
        walk(record, "", 1)
    for stat in stats.values():
        stat.nulls += total - stat.present  # missing counts as null for "always present" checks
    return stats


def suggest_primary_key(stats: Mapping[str, FieldStat]) -> str | None:
    names = [str(n) for n in _settings()["key_names"]]
    candidates = [
        s
        for s in stats.values()
        if s.nulls == 0 and s.values and s.types <= {"int", "string"} and s.unique() and "." not in s.path
    ]

    def rank(s: FieldStat) -> tuple[int, int, str]:
        lowered = s.path.lower()
        named = (
            names.index(lowered) if lowered in names else len(names) + (0 if lowered.endswith("id") else 1)
        )
        return named, len(s.path), s.path

    return min(candidates, key=rank).path if candidates else None


def cursor_kind(values: list[Any]) -> str | None:
    """iso8601 / epoch / epoch_ms when every sampled value looks like a timestamp."""
    if not values:
        return None
    s = _settings()
    if all(isinstance(v, str) for v in values):
        for v in values:
            try:
                datetime.fromisoformat(v.replace("Z", "+00:00"))
            except ValueError:
                return None
            if not re.search(r"\d{4}-\d{2}-\d{2}", v):
                return None
        return "iso8601"
    if all(isinstance(v, int) and not isinstance(v, bool) for v in values):
        if all(int(s["epoch_s_min"]) <= v <= int(s["epoch_s_max"]) for v in values):
            return "epoch"
        ms = int(s["ms_per_s"])
        if all(int(s["epoch_s_min"]) * ms <= v <= int(s["epoch_s_max"]) * ms for v in values):
            return "epoch_ms"
    return None


def suggest_cursor(stats: Mapping[str, FieldStat]) -> tuple[str, str] | None:
    """(path, cursor_type) of the most "updated-at"-like timestamp field."""
    preferred = [str(n) for n in _settings()["cursor_names"]]
    found = []
    for s in stats.values():
        kind = cursor_kind(s.values) if s.nulls == 0 else None
        if kind:
            leaf = s.path.rsplit(".", 1)[-1].lower()
            score = next((i for i, n in enumerate(preferred) if n in leaf), len(preferred))
            found.append((score, len(s.path), s.path, kind))
    if not found:
        return None
    score, _, path, kind = min(found)
    return (path, kind) if score < len(preferred) else None


def suggest_pii(stats: Mapping[str, FieldStat], detectors: tuple[str, ...]) -> dict[str, str]:
    """field path → detector, for string fields whose sampled values look like PII."""
    found: dict[str, str] = {}
    for s in stats.values():
        for value in s.values:
            if isinstance(value, str):
                hit = detect(value, detectors)
                if hit:
                    found[s.path] = hit
                    break
    return found


# ---------------------------------------------------------------- pagination


@dataclass
class PageHint:
    paginate: dict[str, Any] | None
    reason: str


def _find_key(body: Any, names: list[str]) -> str | None:
    if not isinstance(body, Mapping):
        return None
    for key, value in body.items():
        if str(key).lower() in names and value not in (None, "", [], {}):
            return str(key)
    for key, value in body.items():
        if isinstance(value, Mapping):
            inner = _find_key(value, names)
            if inner:
                return f"{key}.{inner}"
    return None


def suggest_pagination(
    body: Any, headers: Mapping[str, str], params: Mapping[str, Any], n_records: int
) -> PageHint:
    s = _settings()
    lowered = {k.lower(): v for k, v in headers.items()}
    if 'rel="next"' in str(lowered.get("link", "")):
        return PageHint({"type": "link_header"}, 'the response has a Link header with rel="next"')
    next_url = _find_key(body, [str(n) for n in s["next_url_names"]])
    if next_url and isinstance(_get(body, next_url), str) and str(_get(body, next_url)).startswith("http"):
        return PageHint({"type": "next_url", "next_path": next_url}, f"'{next_url}' holds the next page URL")
    cursor = _find_key(body, [str(n) for n in s["cursor_token_names"]])
    if cursor:
        param = cursor.rsplit(".", 1)[-1]
        param = {"nextpagetoken": "pageToken", "next_page_token": "page_token", "next_cursor": "cursor"}.get(
            param.lower(), param
        )
        return PageHint(
            {"type": "cursor", "cursor_path": cursor, "param": param},
            f"'{cursor}' looks like a next-page cursor (check the request parameter name)",
        )
    keys = {k.lower(): k for k in params}
    total = _find_key(body, [str(n) for n in s["total_names"]])
    for name in s["page_params"]:
        if name in keys:
            size_param = next((keys[p] for p in s["size_params"] if p in keys), None)
            spec: dict[str, Any] = {
                "type": "page_number",
                "param": keys[name],
                "start": int(str(params[keys[name]]) or 1),
            }
            if size_param:
                spec.update(size_param=size_param, size=int(str(params[size_param])))
            pages = _find_key(body, [str(n) for n in s["total_pages_names"]])
            if pages:
                spec["total_pages_path"] = pages
            return PageHint(spec, f"the URL has a '{keys[name]}' page parameter")
    for name in s["offset_params"]:
        if name in keys:
            limit_param = next((keys[p] for p in s["size_params"] if p in keys), None)
            spec = {
                "type": "offset_limit",
                "offset_param": keys[name],
                "limit_param": limit_param or "limit",
                "limit": int(str(params[limit_param])) if limit_param else max(n_records, 1),
            }
            if total:
                spec["total_path"] = total
            return PageHint(spec, f"the URL has a '{keys[name]}' offset parameter")
    if total and isinstance(_get(body, total), int) and int(_get(body, total)) > n_records > 0:
        return PageHint(
            {
                "type": "offset_limit",
                "offset_param": "offset",
                "limit_param": "limit",
                "limit": n_records,
                "total_path": total,
            },
            f"'{total}' ({_get(body, total)}) is larger than one page ({n_records}); "
            "parameter names are a guess",
        )
    return PageHint(None, "no pagination detected (one page)")


def _get(body: Any, dotted: str) -> Any:
    node = body
    for part in dotted.split("."):
        if not isinstance(node, Mapping):
            return None
        node = node.get(part)
    return node


def safe_name(text: str, fallback: str) -> str:
    """A spec Name (^[a-z][a-z0-9_]{0,62}$) from arbitrary text."""
    name = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    if not name or not name[0].isalpha():
        name = f"{fallback}_{name}".strip("_")
    return name[: int(_settings()["name_max"])] or fallback
