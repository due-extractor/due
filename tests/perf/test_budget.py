"""Performance tier (plan §7, ADR-012): 1M records extracted, PII-hashed, written and committed, with peak
memory inside the memory budget the run was given (`engine.memory`). DUE derives its in-memory limits
(dedup keys, key-index rows, Parquet row group, conversion batch) from that budget, and admits tables
running in parallel inside one run only while they fit.

Each case runs `tests/perf/bench.py` in a fresh process so peak memory is that run's alone.
Not part of the default test run: `pytest -m perf` (a few minutes per case); nightly in CI.
`DUE_PERF_RECORDS` overrides the record count for a quick local check.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from due.units import parse_size
from tests.conftest import REPO_ROOT

pytestmark = pytest.mark.perf

RECORDS = int(os.environ.get("DUE_PERF_RECORDS", "1000000"))
MIB = 1024 * 1024
CASES = [  # (memory budget, format, compression, mode, tables sharing the records in one run)
    ("256MB", "ndjson", "gzip", "full", 1),
    ("256MB", "parquet", "zstd", "full", 1),
    ("256MB", "ndjson", "gzip", "incremental", 1),  # exercises the lookback key index
    ("1GB", "parquet", "zstd", "full", 1),  # a larger budget: larger in-memory limits, still inside it
    ("256MB", "parquet", "zstd", "full", 4),  # tables in parallel inside one run, admitted within budget
    ("1GB", "parquet", "zstd", "full", 4),
]


@pytest.mark.parametrize(
    ("memory", "fmt", "compression", "mode", "tables"),
    CASES,
    ids=[f"{c[0]}-{c[1]}-{c[3]}" + (f"-{c[4]}tables" if c[4] > 1 else "") for c in CASES],
)
def test_million_records_within_the_memory_budget(
    tmp_path: Path, memory: str, fmt: str, compression: str, mode: str, tables: int
) -> None:
    if fmt == "parquet":
        pytest.importorskip("pyarrow")
    command = [sys.executable, "-m", "tests.perf.bench", str(tmp_path), str(RECORDS), fmt, compression]
    out = subprocess.run(
        [*command, mode, memory, str(tables)], capture_output=True, text=True, cwd=REPO_ROOT, check=False
    )
    assert out.returncode == 0, out.stderr[-3000:]
    result = json.loads(out.stdout.strip().splitlines()[-1])
    print(f"\n{memory}/{fmt}/{compression}/{mode}/{tables}: {result}")
    assert result["status"] == ["committed"] * tables, result
    assert result["records"] == RECORDS
    budget_mb = parse_size(memory) / MIB
    assert result["budget_mb"] == round(budget_mb), result  # DUE used the budget it was given
    assert result["peak_mb"] <= budget_mb, result
