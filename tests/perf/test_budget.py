"""Performance tier (plan §7): 1M records extracted, PII-hashed, written and committed in under 200 MB.

Each case runs `tests/perf/bench.py` in a fresh process so peak memory is that run's alone.
Not part of the default test run: `pytest -m perf` (a few minutes per case).
`DUE_PERF_RECORDS` overrides the record count for a quick local check.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import REPO_ROOT

pytestmark = pytest.mark.perf

RECORDS = int(os.environ.get("DUE_PERF_RECORDS", "1000000"))
BUDGET_MB = 200  # NFR: plan §7 perf tier


@pytest.mark.parametrize(
    ("fmt", "compression", "mode"),
    [("ndjson", "gzip", "full"), ("parquet", "zstd", "full"), ("ndjson", "gzip", "incremental")],
    ids=["ndjson-gzip", "parquet-zstd", "incremental-keyindex"],
)
def test_million_records_within_memory_budget(tmp_path: Path, fmt: str, compression: str, mode: str) -> None:
    if fmt == "parquet":
        pytest.importorskip("pyarrow")
    out = subprocess.run(
        [sys.executable, "-m", "tests.perf.bench", str(tmp_path), str(RECORDS), fmt, compression, mode],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        check=False,
    )
    assert out.returncode == 0, out.stderr[-3000:]
    result = json.loads(out.stdout.strip().splitlines()[-1])
    print(f"\n{fmt}/{compression}/{mode}: {result}")
    assert result["status"] == ["committed"], result
    assert result["records"] == RECORDS
    assert result["peak_mb"] < BUDGET_MB, result
