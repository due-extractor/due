"""Performance tier (plan §7, ADR-012): 1M records extracted, PII-hashed, written and committed, with peak
memory inside the memory budget the run was given (`engine.memory`). DUE derives its in-memory limits
(dedup keys, key-index rows, Parquet row group, conversion batch) from that budget.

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
CASES = [  # (memory budget, format, compression, mode)
    ("256MB", "ndjson", "gzip", "full"),
    ("256MB", "parquet", "zstd", "full"),
    ("256MB", "ndjson", "gzip", "incremental"),  # exercises the lookback key index
    ("1GB", "parquet", "zstd", "full"),  # a larger budget: larger in-memory limits, still inside it
]


@pytest.mark.parametrize(
    ("memory", "fmt", "compression", "mode"), CASES, ids=[f"{c[0]}-{c[1]}-{c[3]}" for c in CASES]
)
def test_million_records_within_the_memory_budget(
    tmp_path: Path, memory: str, fmt: str, compression: str, mode: str
) -> None:
    if fmt == "parquet":
        pytest.importorskip("pyarrow")
    out = subprocess.run(
        [
            sys.executable,
            "-m",
            "tests.perf.bench",
            str(tmp_path),
            str(RECORDS),
            fmt,
            compression,
            mode,
            memory,
        ],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        check=False,
    )
    assert out.returncode == 0, out.stderr[-3000:]
    result = json.loads(out.stdout.strip().splitlines()[-1])
    print(f"\n{memory}/{fmt}/{compression}/{mode}: {result}")
    assert result["status"] == ["committed"], result
    assert result["records"] == RECORDS
    budget_mb = parse_size(memory) / MIB
    assert result["budget_mb"] == round(budget_mb), result  # DUE used the budget it was given
    assert result["peak_mb"] <= budget_mb, result
