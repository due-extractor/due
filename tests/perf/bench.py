"""One extraction run sized for the performance budget (plan §7: 1M records under 200 MB).

Usage: python -m tests.perf.bench <workdir> <records> <format> [compression] [full|incremental]
`incremental` also exercises the lookback key index (one window, every key written to it).
Prints one JSON line: records written, pages, seconds, records/s and the process's peak memory (MB).

Pages are generated on the fly by an in-process transport, so the measurement is DUE's own memory:
HTTP client, decoding, records, PII hashing, writing and committing.
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from due.run.runner import run_project
from due.spec.loader import load_project

PAGE = 1000
NOW = datetime(2026, 11, 28, 6, tzinfo=UTC)  # one incremental window: 00:00 to 06:00
MB = 1024 * 1024


def peak_mb() -> float:
    """Peak resident memory of this process, in MB, on Linux, macOS and Windows."""
    if sys.platform == "win32":

        class Counters(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_ulong),
                ("PageFaultCount", ctypes.c_ulong),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        counters = Counters()
        counters.cb = ctypes.sizeof(Counters)
        kernel32, psapi = ctypes.windll.kernel32, ctypes.windll.psapi  # type: ignore[attr-defined]
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p  # a pseudo-handle (-1): keep all its bits
        psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
        if not psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            raise OSError(ctypes.get_last_error(), "GetProcessMemoryInfo failed")
        return float(counters.PeakWorkingSetSize) / MB
    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / MB if sys.platform == "darwin" else peak / 1024  # bytes on macOS, KB on Linux


def record(i: int) -> dict[str, Any]:
    return {
        "id": i,
        "name": f"Customer {i}",
        "email": f"customer{i}@example.com",
        "country": ("IN", "US", "DE", "BR", "JP")[i % 5],
        "balance": round(i * 1.37, 2),
        "active": i % 7 != 0,
        "tags": ["a", "b"] if i % 2 else [],
        "address": {"city": f"City {i % 100}", "zip": f"{i % 99999:05d}"},
        "updated_at": "2026-11-28T01:00:00Z",
    }


def transport(total: int) -> httpx.MockTransport:
    async def handle(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0)  # like a real network call, hand the event loop to other tables
        page = int(request.url.params.get("page", "1"))
        start = (page - 1) * PAGE
        rows = [record(i) for i in range(start + 1, min(start + PAGE, total) + 1)]
        more = start + PAGE < total
        nxt = str(request.url.copy_set_param("page", page + 1)) if more else None
        return httpx.Response(200, json={"customers": rows, "next": nxt})

    return httpx.MockTransport(handle)


HEADER = """\
spec_version: 1
source: {name: bench, base_url: "https://bench.example.test"}
streams:
"""
SOURCE = """\
  customers:
    request: {path: /customers, params: {page: 1}}
    records: customers
    paginate: {type: next_url, next_path: next}
    primary_key: id
    MODE
    pii: {fields: {email: hash}}
"""
FULL = "full_refresh: {grain: day}"
INCREMENTAL = (
    "incremental: {cursor_field: updated_at, param: since, start: '2026-11-28T00:00:00Z', "
    "lookback: 0s, safety_lag: 0s}"
)


def main() -> None:
    work, total, fmt = Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
    compression = sys.argv[4] if len(sys.argv) > 4 else "none"
    incremental = len(sys.argv) > 5 and sys.argv[5] == "incremental"
    memory = sys.argv[6] if len(sys.argv) > 6 else "auto"  # engine.memory; limits derive from it (ADR-012)
    tables = int(sys.argv[7]) if len(sys.argv) > 7 else 1  # tables share `total` records in one due run
    (work / "sources").mkdir(parents=True, exist_ok=True)
    (work / "due_project.yaml").write_text(
        "spec_version: 1\nname: bench\n"
        f"destination: {{url: 'file://./lake', format: {fmt}, compression: {compression}}}\n"
        f"engine: {{memory: {memory}}}\n"
        "pii: {salt: '${BENCH_SALT:-bench-salt-0123456789}'}\n",
        encoding="utf-8",
    )
    mode = INCREMENTAL if incremental else FULL
    names = [f"customers_{i}" for i in range(1, tables + 1)] if tables > 1 else ["customers"]
    streams = "".join(SOURCE.replace("MODE", mode).replace("  customers:", f"  {n}:") for n in names)
    (work / "sources" / "bench.yaml").write_text(HEADER + streams, encoding="utf-8")
    project = load_project(work)
    started = time.perf_counter()
    result = asyncio.run(run_project(project, transport=transport(total // tables), now=NOW))
    seconds = time.perf_counter() - started
    units = result.units
    written = sum(u.counts.get("written", 0) for u in units)
    out = {
        "status": [u.status for u in units],
        "records": written,
        "pages": sum(u.counts.get("pages", 0) for u in units),
        "error": [u.error for u in units if u.error],
        "seconds": round(seconds, 1),
        "records_per_s": round(written / seconds),
        "peak_mb": round(peak_mb(), 1),
        "budget_mb": result.budget.get("mb"),
        "due_peak_mb": max((u.cost.get("peak_mb") or 0) for u in units) if units else None,
        "parallel": max((u.cost.get("parallel") or 1) for u in units) if units else None,
    }
    print(json.dumps(out))


if __name__ == "__main__":
    main()
