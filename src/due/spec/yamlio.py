"""Strict YAML reading for specs.

* YAML 1.2-style booleans: only `true`/`false`, so keys like `on:` (alert rules) and values like
  `NO` (Norway) stay strings instead of turning into booleans.
* Duplicate keys are an error (PyYAML silently keeps the last one).
* A line map records the source line of every key path, for precise error messages.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from due.errors import ConfigError, Issue

LineMap = dict[tuple[str | int, ...], int]


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader with YAML 1.2 booleans and duplicate-key detection."""


# Drop the YAML 1.1 bool resolver (yes/no/on/off/y/n) and re-add a strict true/false one.
_StrictLoader.yaml_implicit_resolvers = {
    first: [(tag, rx) for tag, rx in resolvers if tag != "tag:yaml.org,2002:bool"]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.copy().items()
}
_StrictLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool",
    re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"),
    list("tTfF"),
)


def _construct_mapping(loader: _StrictLoader, node: MappingNode, deep: bool = False) -> dict[Any, Any]:
    seen: dict[Any, int] = {}
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=True)
        if key in seen:
            raise yaml.constructor.ConstructorError(
                None,
                None,
                f"duplicate key {key!r} (first defined on line {seen[key]})",
                key_node.start_mark,
            )
        seen[key] = key_node.start_mark.line + 1
    return dict(loader.construct_pairs(node, deep=deep))


_StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)


def _walk(node: Node, path: tuple[str | int, ...], out: LineMap) -> None:
    out[path] = node.start_mark.line + 1
    if isinstance(node, MappingNode):
        for key_node, value_node in node.value:
            key = key_node.value if isinstance(key_node, ScalarNode) else str(key_node.start_mark)
            out[(*path, key)] = key_node.start_mark.line + 1
            _walk(value_node, (*path, key), out)
    elif isinstance(node, SequenceNode):
        for i, item in enumerate(node.value):
            _walk(item, (*path, i), out)


@dataclass(frozen=True)
class YamlDoc:
    path: Path
    data: dict[str, Any]
    lines: LineMap = field(default_factory=dict)

    def line_of(self, path: tuple[str | int, ...]) -> int | None:
        """Line of the deepest existing prefix of `path` (best effort)."""
        for i in range(len(path), -1, -1):
            if path[:i] in self.lines:
                return self.lines[path[:i]]
        return None


def load_text(text: str, source: Path) -> YamlDoc:
    try:
        loader = _StrictLoader(text)
        try:
            node = loader.get_single_node()
            data = loader.construct_document(node) if node is not None else {}
        finally:
            loader.dispose()
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        line = mark.line + 1 if mark is not None else None
        problem = getattr(exc, "problem", None) or str(exc)
        raise ConfigError([Issue(f"invalid YAML: {problem}", file=source, line=line)]) from exc
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError([Issue("top level must be a mapping (key: value)", file=source, line=1)])
    lines: LineMap = {}
    if node is not None:
        _walk(node, (), lines)
    return YamlDoc(path=source, data=data, lines=lines)


def load_file(path: Path) -> YamlDoc:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError([Issue(f"cannot read file: {exc.strerror}", file=path)]) from exc
    return load_text(text, path)


def load_plain(text: str) -> Any:
    """Strict-load a YAML snippet (used for defaults and env-var override values)."""
    # _StrictLoader subclasses yaml.SafeLoader (bandit B506 sees only the call)
    return yaml.load(text, Loader=_StrictLoader)  # nosec B506
