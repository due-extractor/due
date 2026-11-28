"""Planner (LLD §4.1): expand streams × partitions into work units with frozen windows.

Unit kinds: `incremental` (window from state), `full` (snapshot grain), `explicit` (backfill or
retry: a given window), and `snapshot` (delete detection: full key scan that writes tombstones).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from due.lake.layout import StreamLayout
from due.lake.store import Store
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
    kind: str  # incremental | full | explicit | snapshot
    state: dict[str, Any] = field(default_factory=dict)
    up_to_date: bool = False
    resume: dict[str, Any] | None = None  # staged checkpoint of an unfinished attempt (G6)


def _full_window(grain: str, now: datetime, run_id: str) -> tuple[str, str]:
    if grain == "hour":
        return f"full@{now:%Y-%m-%dT%H}", now.strftime(_DT)
    if grain == "run":
        return f"full@{run_id}", now.strftime(_DT)
    return f"full@{now:%Y-%m-%d}", now.strftime(_DT)


def _dt_of(window: Window, now: datetime) -> str:
    start = window.start
    return (start if isinstance(start, datetime) else now).astimezone(UTC).strftime(_DT)


def _seq(state: dict[str, Any], window_id: str) -> int:
    windows: dict[str, Any] = state.get("windows", {})
    return int(windows[window_id]["seq"]) if window_id in windows else int(state.get("next_seq", 1))


def plan_stream(
    store: Store,
    layout: StreamLayout,
    stream: m.Stream,
    *,
    now: datetime,
    run_id: str,
    engine: TemplateEngine,
    partition_options: list[dict[str, Any]] | None = None,
    windows: list[Window] | None = None,
) -> list[UnitPlan]:
    """Units for every partition. `windows` replaces state-derived windows (backfill / retry)."""
    units: list[UnitPlan] = []
    for values in partition_options if partition_options is not None else partitions(stream):
        slug = partition_slug(values)
        state = store.read_json(layout.state(slug))[0] or {}
        if windows is not None:
            for win in windows:
                units.append(
                    UnitPlan(
                        layout.source,
                        layout.stream,
                        values,
                        slug,
                        win,
                        win.id,
                        _dt_of(win, now),
                        _seq(state, win.id),
                        "explicit",
                        state,
                    )
                )
            continue
        if stream.incremental is None:
            grain = stream.full_refresh.grain if stream.full_refresh else "day"
            window_id, dt = _full_window(grain, now, run_id)
            unit = UnitPlan(
                layout.source,
                layout.stream,
                values,
                slug,
                Window(None, None, "full"),
                window_id,
                dt,
                _seq(state, window_id),
                "full",
                state,
            )
        else:
            window = _incremental_window(stream, state, now, engine)
            unit = UnitPlan(
                layout.source,
                layout.stream,
                values,
                slug,
                window,
                window.id,
                _dt_of(window, now),
                _seq(state, window.id),
                "incremental",
                state,
            )
            unit.up_to_date = _empty(window)
        units.append(unit)
        snapshot = snapshot_unit(layout, stream, values, slug, state, now)
        if snapshot is not None:
            units.append(snapshot)
    return units


def snapshot_unit(
    layout: StreamLayout,
    stream: m.Stream,
    values: dict[str, Any],
    slug: str | None,
    state: dict[str, Any],
    now: datetime,
) -> UnitPlan | None:
    """Delete detection (LLD §4.5): due when no snapshot exists yet or `deletes.every` has passed."""
    if stream.deletes is None:
        return None
    last = state.get("last_snapshot") or {}
    at = last.get("at")
    if at and now - datetime.fromisoformat(at) < stream.deletes.every:
        return None
    window_id = f"snapshot@{now:%Y-%m-%dT%H}"
    known = window_id in state.get("windows", {})
    seq = _seq(state, window_id) if known else int(state.get("next_seq", 1)) + 1  # after the data window
    return UnitPlan(
        layout.source,
        layout.stream,
        values,
        slug,
        Window(None, now, "snapshot"),
        window_id,
        now.strftime(_DT),
        seq,
        "snapshot",
        state,
    )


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
    if inc.cursor_type == "int":
        return Window(parse_cursor(watermark, "int"), None)
    lookback: timedelta = inc.lookback
    return Window(parse_cursor(watermark, "iso8601") - lookback, now - inc.safety_lag)


def _empty(window: Window) -> bool:
    try:
        return window.start is not None and window.end is not None and window.start >= window.end
    except TypeError:
        return False


def backfill_windows(stream: m.Stream, start: datetime, end: datetime) -> list[Window]:
    """Explicit windows for `due backfill`, split by window_size when the stream defines one."""
    size = stream.incremental.window_size if stream.incremental else None
    if size is None and isinstance(stream.paginate, m.TimeWindowPaginator):
        size = stream.paginate.window_size
    if size is None:
        return [Window(start, end, "explicit")]
    out, cur = [], start
    while cur < end:
        nxt = min(cur + size, end)
        out.append(Window(cur, nxt, "explicit"))
        cur = nxt
    return out
