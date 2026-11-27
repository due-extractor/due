"""Layered settings merge with origin tracking (ADR-011).

Precedence, lowest first: defaults → project → profile → source → stream → env → CLI.
Rules: mappings deep-merge; lists and scalars replace; an explicit `null` in a higher layer wins.
"""

from __future__ import annotations

import copy
from collections.abc import Iterable, Mapping
from typing import Any

Path_ = tuple[str, ...]
Origins = dict[Path_, str]


def deep_merge(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """Return a new dict: `override` merged onto `base` (inputs are not mutated)."""
    out: dict[str, Any] = copy.deepcopy(dict(base))
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(out.get(key), Mapping):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _leaf_paths(data: Mapping[str, Any], prefix: Path_ = ()) -> Iterable[Path_]:
    for key, value in data.items():
        path = (*prefix, str(key))
        if isinstance(value, Mapping) and value:
            yield from _leaf_paths(value, path)
        else:
            yield path


def layered_merge(layers: Iterable[tuple[str, Mapping[str, Any] | None]]) -> tuple[dict[str, Any], Origins]:
    """Merge named layers in order and record which layer set every leaf value."""
    merged: dict[str, Any] = {}
    origins: Origins = {}
    for name, layer in layers:
        if not layer:
            continue
        for path in _leaf_paths(layer):
            value = get_path(layer, path)
            if isinstance(value, Mapping) and not value and any(p[: len(path)] == path for p in origins):
                continue  # an empty mapping merges as a no-op onto existing values
            # a scalar/list replacing a mapping (or vice versa) invalidates deeper origins
            for existing in [p for p in origins if p[: len(path)] == path and p != path]:
                del origins[existing]
            for i in range(1, len(path)):
                origins.pop(path[:i], None)
            origins[path] = name
        merged = deep_merge(merged, layer)
    return merged, origins


def prefix_origins(origins: Origins, prefix: Path_) -> Origins:
    return {(*prefix, *path): layer for path, layer in origins.items()}


def get_path(data: Mapping[str, Any], path: Path_) -> Any:
    cur: Any = data
    for key in path:
        if not isinstance(cur, Mapping) or key not in cur:
            return None
        cur = cur[key]
    return cur
