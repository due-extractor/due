"""Planner (LLD §4.1): expand streams × partitions into work units with frozen windows."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from due.lake.layout import StreamLayout
from due.lake.store import LocalStore
from due.run.records import parse_cursor
from due.sources.window import Window, initial_window, partition_slug, partitions
from due.spec import models as m
from due.spec.templating import TemplateEngine

_DT = "%Y-%m-%d"


@dataclass
class UnitPlan:
    source: str
    stream: str
    partition_values: dict[str, Any]
    partition: str | None
    window: Window
    window_id: str
    dt: str
    seq: int
    kind: str  # incremental | full
    state: dict[str, Any] = field(default_factory=dict)
    state_version: str = ""
    up_to_date: bool = False


def _full_window(grain: str, now: datetime, run_id: str) -> tuple[str, str]:
    if grain == "hour":
        return f"full@{now:%Y-%m-%dT%H}", now.strftime(_DT)
    if grain == "run":
        return f"full@{run_id}", now.strftime(_DT)
    return f"full@{now:%Y-%m-%d}", now.strftime(_DT)


def plan_stream(
    store: LocalStore,
    layout: StreamLayout,
    stream: m.Stream,
    *,
    now: datetime,
    run_id: str,
    engine: TemplateEngine,
    partition_options: list[dict[str, Any]] | None = None,
) -> list[UnitPlan]:
    units: list[UnitPlan] = []
    for values in partition_options if partition_options is not None else partitions(stream):
        slug = partition_slug(values)
        state, version = store.read_json(layout.state(slug))
        state = state or {}
        windows: dict[str, Any] = state.get("windows", {})
        next_seq = int(state.get("next_seq", 1))
        if stream.incremental is None:
            grain = stream.full_refresh.grain if stream.full_refresh else "day"
            window_id, dt = _full_window(grain, now, run_id)
            window = Window(None, None, "full")
            kind = "full"
        else:
            window = _incremental_window(stream, state, now, engine)
            window_id = window.id
            start = window.start
            dt = (start if isinstance(start, datetime) else now).astimezone(UTC).strftime(_DT)
            kind = "incremental"
        seq = int(windows[window_id]["seq"]) if window_id in windows else next_seq
        unit = UnitPlan(
            layout.source, layout.stream, values, slug, window, window_id, dt, seq, kind, state, version
        )
        if kind == "incremental" and _empty(window):
            unit.up_to_date = True
        units.append(unit)
    return units


def _incremental_window(
    stream: m.Stream, state: dict[str, Any], now: datetime, engine: TemplateEngine
) -> Window:
    inc = stream.incremental
    assert inc is not None
    watermark = state.get("watermark")
    if watermark is None:
        first = initial_window(stream, engine, now)
        assert first is not None
        return first
    mark = parse_cursor(watermark, "int" if inc.cursor_type == "int" else "iso8601")
    if inc.cursor_type == "int":
        return Window(mark, None)
    lookback: timedelta = inc.lookback
    return Window(mark - lookback, now - inc.safety_lag)


def _empty(window: Window) -> bool:
    try:
        return window.start is not None and window.end is not None and window.start >= window.end
    except TypeError:
        return False
