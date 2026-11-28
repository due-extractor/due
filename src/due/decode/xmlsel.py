"""XML/SOAP decoding with XPath selection (SPEC §3.4).

Uses lxml (extra `xml`) for full XPath when installed; otherwise the standard library's
ElementTree subset (`//tag[@attr]`, namespaces) via defusedxml, which protects against XML bombs.

Element → record: attributes become fields (no `@`, namespace stripped); leaf children become
fields named by their local tag; repeated children become lists; nested elements become nested
records; `inherit_attributes` copies attributes from ancestor elements.
"""

from __future__ import annotations

import importlib.util
from typing import Any

from defusedxml import ElementTree as SafeET

from due._brand import DIST
from due.errors import DecodeError
from due.spec import models as m


def _local(tag: Any) -> str:
    text = str(tag)
    return text.rsplit("}", 1)[-1] if "}" in text else text.split(":")[-1]


def element_to_record(
    el: Any, inherit: dict[str, str] | None = None, text_key: str = "value"
) -> dict[str, Any]:
    record: dict[str, Any] = dict(inherit or {})
    record.update({_local(k): v for k, v in el.attrib.items()})
    children = list(el)
    if not children:
        text = (el.text or "").strip()
        if text:
            record[text_key] = text
        return record
    for child in children:
        if not isinstance(child.tag, str):  # comments / processing instructions
            continue
        key = _local(child.tag)
        value: Any
        if len(child) or child.attrib:
            value = element_to_record(child, text_key=text_key)
        else:
            value = (child.text or "").strip()
        if key in record:
            existing = record[key]
            record[key] = [*existing, value] if isinstance(existing, list) else [existing, value]
        else:
            record[key] = value
    return record


def _ancestors_attrs(el: Any, parents: dict[Any, Any], names: list[str]) -> dict[str, str]:
    found: dict[str, str] = {}
    node = parents.get(el)
    while node is not None and len(found) < len(names):
        for k, v in node.attrib.items():
            local = _local(k)
            if local in names and local not in found:
                found[local] = v
        node = parents.get(node)
    return found


def _stdlib_path(xpath: str) -> str:
    """Translate the absolute forms users write into ElementTree's relative path syntax."""
    if xpath.startswith("//"):
        return "." + xpath
    if xpath.startswith("/"):
        parts = xpath.lstrip("/").split("/", 1)
        return "./" + parts[1] if len(parts) > 1 else "."
    return xpath


def records(data: bytes, xpath: str | None, spec: m.Decode) -> list[dict[str, Any]]:
    namespaces = dict(spec.namespaces or {})
    inherit = list(spec.xml.inherit_attributes) if spec.xml else []
    if importlib.util.find_spec("lxml") is not None:
        return _with_lxml(data, xpath, namespaces, inherit)
    try:
        root = SafeET.fromstring(data)
    except SafeET.ParseError as exc:
        raise DecodeError(f"invalid XML: {exc}") from exc
    if not xpath or xpath == "$":
        return [element_to_record(root)]
    try:
        matches = root.findall(_stdlib_path(xpath), namespaces)
    except (SyntaxError, KeyError, TypeError, ValueError) as exc:  # ElementTree reports bad paths variously
        raise DecodeError(
            f"invalid XPath {xpath!r} (install {DIST}[xml] for full XPath support): {exc}"
        ) from exc
    parents = {child: parent for parent in root.iter() for child in parent} if inherit else {}
    return [
        element_to_record(el, _ancestors_attrs(el, parents, inherit) if inherit else None) for el in matches
    ]


def _with_lxml(
    data: bytes, xpath: str | None, namespaces: dict[str, str], inherit: list[str]
) -> list[dict[str, Any]]:
    from lxml import etree

    parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False)
    try:
        root = etree.fromstring(data, parser=parser)
    except etree.XMLSyntaxError as exc:
        raise DecodeError(f"invalid XML: {exc}") from exc
    dtd = root.getroottree().docinfo.internalDTD
    if dtd is not None and any(True for _ in dtd.iterentities()):
        # same policy as defusedxml on the core path: entity declarations enable expansion attacks
        raise DecodeError("invalid XML: entity declarations are not allowed (entity-expansion protection)")
    if not xpath or xpath == "$":
        return [element_to_record(root)]
    try:
        matches = root.xpath(xpath, namespaces=namespaces)
    except etree.XPathError as exc:
        raise DecodeError(f"invalid XPath {xpath!r}: {exc}") from exc
    out = []
    for el in matches:
        if not hasattr(el, "attrib"):
            out.append({"value": str(el)})
            continue
        found: dict[str, str] = {}
        for anc in el.iterancestors():
            for k, v in anc.attrib.items():
                local = _local(k)
                if local in inherit and local not in found:
                    found[local] = v
        out.append(element_to_record(el, found))
    return out
