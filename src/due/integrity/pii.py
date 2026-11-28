"""PII protection (SPEC §3.7), applied before anything is written, `_rejected/` included.

Explicit `pii.fields` rules always win. Detection then scans the remaining string values with the
built-in detectors (patterns in defaults.yaml, ADR-011). A value that looks like PII gets the
project's `default_action` and its field is *flagged*: every later value of that field in the unit
gets the same action, so a column is protected consistently from then on. Each newly flagged field
raises one `pii.detected` event, so the choice can be made explicit (for example `body: allow`).
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from due.spec.loader import builtin_defaults

_LIST = "[]"
_IPV4_PARTS = 4  # due: allow-literal (an IPv4 address has four octets by definition)


def _settings() -> dict[str, Any]:
    pii: dict[str, Any] = builtin_defaults()["internal"]["pii"]
    return pii


def _get(record: Mapping[str, Any], dotted: str) -> Any:
    node: Any = record
    for part in dotted.split("."):
        if not isinstance(node, Mapping) or part not in node:
            return None
        node = node[part]
    return node


def protect(value: Any, action: str, salt: str) -> Any:
    """One value through `hash` or `mask` (`drop` and `allow` are handled by the caller)."""
    if value is None:
        return None
    if action == "hash":
        return hashlib.sha256((salt + str(value)).encode("utf-8")).hexdigest()
    if action == "mask":
        settings = _settings()
        keep, char = int(settings["mask_keep_last"]), str(settings["mask_char"])
        text = str(value)
        return char * max(len(text) - keep, 0) + text[-keep:] if len(text) > keep else char * len(text)
    return value


@dataclass(frozen=True)
class PiiPolicy:
    """Explicit field actions only (`pii.fields`)."""

    fields: Mapping[str, str]
    salt: str

    def apply(self, record: dict[str, Any]) -> dict[str, Any]:
        for path, action in self.fields.items():
            if action == "allow":
                continue
            parent, _, leaf = path.rpartition(".")
            holder = _get(record, parent) if parent else record
            if not isinstance(holder, dict) or leaf not in holder:
                continue
            if action == "drop":
                del holder[leaf]
            else:
                holder[leaf] = protect(holder[leaf], action, self.salt)
        return record


# ---------------------------------------------------------------- detectors


@lru_cache(maxsize=1)
def _compiled() -> dict[str, tuple[str, re.Pattern[str], dict[str, Any]]]:
    out: dict[str, tuple[str, re.Pattern[str], dict[str, Any]]] = {}
    for name, spec in _settings()["detectors"].items():
        mode = "search" if "search" in spec else "full"
        out[name] = (mode, re.compile(str(spec[mode]).strip()), dict(spec))
    return out


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2:  # due: allow-literal (every second digit from the right)
            n *= 2  # due: allow-literal (Luhn doubling)
            n -= 9 if n > 9 else 0  # due: allow-literal (Luhn digit sum)
        total += n
    return total % 10 == 0  # due: allow-literal (Luhn checksum base)


def _confirm(name: str, value: str, spec: Mapping[str, Any]) -> bool:
    """Extra checks that keep full-match detectors from flagging IDs, dates and versions."""
    digits = re.sub(r"\D", "", value)
    if "min_digits" in spec and not int(spec["min_digits"]) <= len(digits) <= int(spec["max_digits"]):
        return False
    if name == "phone":
        if _is_ip(value):
            return False
        return value.startswith("+") or value != digits  # bare digit strings are IDs, not phone numbers
    if name == "card":
        return bool(re.match(str(spec["prefixes"]), digits)) and _luhn(digits)
    if name == "ip":
        try:
            address = ipaddress.ip_address(value)
        except ValueError:
            return False
        return address.version != _IPV4_PARTS or value.count(".") == _IPV4_PARTS - 1
    return True


def _plausible_hit(value: str, hit: re.Match[str], spec: Mapping[str, Any]) -> bool:
    """For search detectors: drop hits inside URLs and "domains" that are file extensions."""
    text = hit.group(0)
    if text.rsplit(".", 1)[-1].lower() in {str(t).lower() for t in spec.get("not_tlds", [])}:
        return False
    if spec.get("skip_in_urls"):
        start = max(value.rfind(" ", 0, hit.start()), value.rfind("\n", 0, hit.start())) + 1
        token = value[start : hit.end()]
        if "://" in token and not token.lower().startswith("mailto:"):
            return False
    return True


def detect(value: str, detectors: tuple[str, ...]) -> str | None:
    """The first detector that recognises `value`, or None."""
    compiled = _compiled()
    for name in detectors:
        if name not in compiled:
            continue
        mode, pattern, spec = compiled[name]
        if mode == "full":
            if pattern.fullmatch(value) and _confirm(name, value, spec):
                return name
        elif any(_plausible_hit(value, hit, spec) for hit in pattern.finditer(value)):
            return name
    return None


# ---------------------------------------------------------------- explicit rules + detection


@dataclass
class PiiGuard:
    """Explicit rules plus detection for one unit (one stream window)."""

    policy: PiiPolicy
    detectors: tuple[str, ...] = ()
    default_action: str = "hash"
    key_fields: frozenset[str] = frozenset()
    """primary_key / cursor_field paths: mask or drop would break keys there, so they are hashed."""
    flagged: dict[str, str] = field(default_factory=dict)
    events: list[dict[str, Any]] = field(default_factory=list)
    hashed: bool = False

    @property
    def fields(self) -> Mapping[str, str]:
        return self.policy.fields

    def apply(self, record: dict[str, Any]) -> dict[str, Any]:
        self.policy.apply(record)
        if any(a == "hash" for a in self.policy.fields.values()):
            self.hashed = True
        if self.detectors:
            self._scan(record, "")
        return record

    def _covered(self, path: str) -> bool:
        return any(path == rule or path.startswith(rule + ".") for rule in self.policy.fields)

    def _action(self, path: str) -> str:
        action = self.default_action
        if path in self.key_fields and action in ("mask", "drop"):
            return "hash"
        return action

    def _check(self, path: str, value: str) -> str | None:
        """The action to apply to this string value, or None to leave it."""
        if path not in self.flagged:
            found = detect(value, self.detectors)
            if found is None:
                return None
            action = self._action(path)
            self.flagged[path] = found
            self.events.append({"event": "pii.detected", "field": path, "detector": found, "action": action})
        return self._action(path)

    def _scan(self, node: dict[str, Any], prefix: str) -> None:
        for key in list(node):
            path = f"{prefix}{key}"
            if self._covered(path):
                continue
            value = node[key]
            if isinstance(value, dict):
                self._scan(value, path + ".")
            elif isinstance(value, list):
                self._scan_list(value, path + _LIST)
            elif isinstance(value, str) or (path in self.flagged and value is not None):
                action = self._check(path, value) if isinstance(value, str) else self._action(path)
                if action is None or action == "allow":
                    continue
                if action == "drop":
                    del node[key]
                else:
                    node[key] = protect(value, action, self.policy.salt)
                    self.hashed = self.hashed or action == "hash"

    def _scan_list(self, items: list[Any], path: str) -> None:
        for i, item in enumerate(items):
            if isinstance(item, dict):
                self._scan(item, path + ".")
            elif isinstance(item, str):
                action = self._check(path, item)
                if action is None or action == "allow":
                    continue
                items[i] = None if action == "drop" else protect(item, action, self.policy.salt)
                self.hashed = self.hashed or action == "hash"
