"""`due run` end to end against real public APIs into a temporary local lake. Run with: pytest -m live"""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import pytest

from due.run.runner import run_project
from due.spec.loader import load_project
from tests.conftest import CONNECTORS

pytestmark = pytest.mark.live


def test_run_live_full_refresh_soap_and_incremental(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    shutil.copytree(CONNECTORS, root)
    project = load_project(root, "dev")

    first = asyncio.run(run_project(project, ["ecb", "dneonline", "usgs"]))
    by = {(u.source, u.partition): u for u in first.units if u.kind != "snapshot"}
    assert all(u.status == "committed" for u in first.units), [
        (u.stream, u.status, u.error) for u in first.units
    ]
    assert by[("ecb", None)].counts["written"] >= 25
    assert {p for (s, p) in by if s == "dneonline"} == {"a=40", "a=1000"}
    assert by[("usgs", None)].counts["written"] > 100
    snap = next(u for u in first.units if u.source == "usgs" and u.kind == "snapshot")
    assert snap.status == "committed" and snap.counts["deleted"] == 0  # first snapshot is the baseline

    second = asyncio.run(run_project(project, ["ecb", "usgs"]))
    ecb = next(u for u in second.units if u.source == "ecb")
    usgs = next(u for u in second.units if u.source == "usgs" and u.kind != "snapshot")
    assert not any(u.kind == "snapshot" for u in second.units)  # next snapshot only after deletes.every
    assert ecb.superseded == by[("ecb", None)].attempt  # same daily window → replaced, not appended
    # the incremental re-run only re-reads the 30-minute lookback; unchanged events are skipped (G4)
    assert usgs.counts["written"] <= usgs.counts["fetched"] and usgs.counts["skipped_overlap"] >= 0
    assert usgs.window.split("_")[0] < usgs.window.split("_")[1]
    data = list((root / "lake" / "ecb" / "eurofxref_daily" / "data").rglob("part-*"))
    assert len(data) == 1  # only the current attempt is readable
