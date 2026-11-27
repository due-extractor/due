from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from due.errors import ConfigError
from due.spec.merge import deep_merge, get_path, layered_merge
from due.spec.yamlio import load_text
from due.units import format_duration, parse_duration, parse_size

# ---------------------------------------------------------------- units


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("500ms", timedelta(milliseconds=500)),
        ("30s", timedelta(seconds=30)),
        ("15m", timedelta(minutes=15)),
        ("1.5h", timedelta(minutes=90)),
        ("7d", timedelta(days=7)),
        ("2w", timedelta(weeks=2)),
        (45, timedelta(seconds=45)),
        (timedelta(hours=1), timedelta(hours=1)),
    ],
)
def test_parse_duration(raw: object, expected: timedelta) -> None:
    assert parse_duration(raw) == expected


@pytest.mark.parametrize("raw", ["", "10", "5 years", "-1s", True, -3, None])
def test_parse_duration_rejects(raw: object) -> None:
    with pytest.raises(ValueError):
        parse_duration(raw)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("128MB", 128 * 1024**2), ("1GiB", 1024**3), ("512kb", 512 * 1024), (42, 42), ("7", 7)],
)
def test_parse_size(raw: object, expected: int) -> None:
    assert parse_size(raw) == expected


@pytest.mark.parametrize("raw", ["big", "-1MB", -5, False, 1.5])
def test_parse_size_rejects(raw: object) -> None:
    with pytest.raises(ValueError):
        parse_size(raw)


def test_format_duration() -> None:
    assert format_duration(timedelta(hours=2)) == "2h"
    assert format_duration(timedelta(minutes=90)) == "90m"
    assert format_duration(timedelta(days=14)) == "2w"
    assert format_duration(timedelta(milliseconds=1500)) == "1.5s"


# ---------------------------------------------------------------- merge


def test_deep_merge_rules() -> None:
    base = {"a": {"x": 1, "y": [1, 2]}, "b": 1, "c": {"k": 1}}
    over = {"a": {"y": [3]}, "b": None, "c": "flat"}
    assert deep_merge(base, over) == {"a": {"x": 1, "y": [3]}, "b": None, "c": "flat"}
    assert base["a"]["y"] == [1, 2]  # inputs untouched


def test_layered_merge_tracks_origins() -> None:
    merged, origins = layered_merge(
        [
            ("defaults", {"retry": {"max": 5, "backoff": {"initial": "1s"}}, "headers": {}}),
            ("project", {"retry": {"max": 3}}),
            ("stream", {"retry": {"backoff": "fixed"}, "headers": {"A": "1"}}),
            ("empty", None),
        ]
    )
    assert merged == {"retry": {"max": 3, "backoff": "fixed"}, "headers": {"A": "1"}}
    assert origins[("retry", "max")] == "project"
    assert origins[("retry", "backoff")] == "stream"
    assert ("retry", "backoff", "initial") not in origins
    assert origins[("headers", "A")] == "stream"
    assert get_path(merged, ("retry", "missing")) is None


def test_empty_mapping_does_not_steal_origins() -> None:
    _, origins = layered_merge([("defaults", {"d": {"url": "x"}}), ("source", {"d": {}})])
    assert origins == {("d", "url"): "defaults"}


# ---------------------------------------------------------------- yaml


def test_yaml_12_booleans_and_lines() -> None:
    doc = load_text("rules:\n  - on: [run.failed]\ncountry: NO\nflag: true\n", Path("p.yaml"))
    assert doc.data == {"rules": [{"on": ["run.failed"]}], "country": "NO", "flag": True}
    assert doc.line_of(("country",)) == 3
    assert doc.line_of(("rules", 0, "on")) == 2
    assert doc.line_of(("rules", 0, "on", "deeper")) == 2


def test_yaml_duplicate_key_is_error() -> None:
    with pytest.raises(ConfigError, match="duplicate key 'a'"):
        load_text("a: 1\nb: 2\na: 3\n", Path("d.yaml"))


@pytest.mark.parametrize(("text", "msg"), [("a: [1\n", "invalid YAML"), ("- 1\n- 2\n", "top level")])
def test_yaml_bad_documents(text: str, msg: str) -> None:
    with pytest.raises(ConfigError, match=msg):
        load_text(text, Path("x.yaml"))


def test_yaml_empty_document() -> None:
    assert load_text("", Path("e.yaml")).data == {}
