# Experiment: DUE under Airflow — memory, CPU, queueing and API limits (2026-12-01)

**Why:** decide how DUE should size itself for any deployment, instead of one fixed memory number.
The nightly perf job on GitHub's x86 runner had shown Parquet at 206–209 MB against a fixed 200 MB
budget (175 MB on the ARM VM), which raised the question of what the budget should be at all.
**Outcome:** [ADR-012](../adr/ADR-012-resource-aware-execution.md), plan Change 9.

## Setup
- **Machine:** the test VM, 2 ARM (aarch64) CPUs, 12 GB RAM. About 5.6 GB was available; Airflow, Keycloak and nginx share it.
- **Airflow:** 3.4.0 standalone, LocalExecutor, SQLite metadata DB. Settings: `parallelism` 32, `max_active_tasks_per_dag` 16. Airflow's settings were not changed.
- **DUE:** built from `main` at 53a7a97, installed in its own venv (`/opt/due/venv`) with the locked dependency versions.
- **Project:** 30 tables.
  - **12 real public APIs** that finish naturally: Countries, DNE Online, DummyJSON, ECB, GitHub, Hacker News ×2, JSONPlaceholder, Open-Meteo, PokeAPI, Rick and Morty, USGS.
  - **18 synthetic tables** from a local API on 127.0.0.1, 50 to 600,000 rows each: Parquet for crm, shop and hr; NDJSON for billing and ref; one 60 MB single-response table (`finance.report`).
  - The synthetic API enforces **shared** rate limits like a real one: `crm` 20 req/s and `billing` 5 req/s across all callers, answering 429 with `Retry-After` beyond that.
- **Measurement:**
  - Each Airflow task ran `due run <table>` through a wrapper that recorded the DUE process's peak RSS, duration, records and exit code.
  - A watchdog sampled VM memory every 2 s, with a safety stop below 700 MB available (never triggered).
- Excluded: NASA (shared demo-key quota) and REST Countries (needs a key). NYC 311, Stack Exchange and Wikipedia were also left out: their data never ends, so a run stops at a safety limit, which counts as not committed (exit 3).

## Results

### Same 30 tables, three ways (2.74M records each time, all committed, exit 0)

| | How | Time | Most at once | DUE RSS total (peak) | VM available (lowest) |
|---|---|---|---|---|---|
| **A** fixed pool | Airflow pool, 8 slots, 1 slot per table | 6 m 30 s | 8 | 1.13 GB | 3.9 GB |
| **B** memory-weighted | Airflow pool of 45 slots (= (available MB − 1 GB) / 100 MB); each table took `ceil(measured peak × 1.25 / 100 MB)` slots from run A | **5 m 55 s** | 25 | 1.62 GB | 3.2 GB |
| **C** single task | one `due run` for all 30 tables | 9 m 45 s | 1 process, **one table at a time** (see note) | **0.41 GB** | 4.3 GB |

### Memory per table (run A; run B matched within ~2%)
- **About 52 MB:** tiny tables and most real APIs (DUE's base cost).
- **91–106 MB:** heavy NDJSON tables (billing, 100k–200k rows).
- **148–213 MB:** heavy Parquet tables (crm, shop, hr, 50k–600k rows).
- **329 MB (B: 335 MB):** `finance.report`, the single 60 MB JSON response. That's more than any paged table.

### API limits: 3 crm tables, page size 200 (1,500 requests), against crm's shared 20 req/s

| | How | Time | 429 responses |
|---|---|---|---|
| **D1** uncoordinated | 3 processes in parallel, each configured with the full 20 req/s | **89 s** | 85 (5%) |
| **D2** static split | 3 in parallel, each configured with 7 req/s | 120 s | 25 |
| **D3** serial | one table after another at 20 req/s | 115 s | 0 |

## Findings
1. **Queueing works as expected.** Mid-run in A: 7 running, 1 queued, 15 scheduled. Waiting tables start as slots free, with no batches.
2. **Table count doesn't decide resources.** Concurrency does, measured on three axes: memory, CPU and API budget.
3. **Per-table memory varies 6× and is predictable.** Measured history from one run sized the next accurately. Weighted slots ran 25 tables safely where a fixed pool ran 8.
4. **On this VM, CPU is the binding limit, not memory.** More than 3 GB stayed free even at 25 concurrent tables. The biggest tables (about 5 min) were CPU-starved, so total time barely improved past 8 at once.
5. **One DUE process uses at most about one CPU core** (Python's GIL). C used a quarter of the memory but took 65% longer than B.
   - **Correction (found while building M9 stage 1):** `due run` executes units one at a time, because `run.max_concurrency` was never built. So C ran its 30 tables strictly in sequence.
   - Within a unit, async I/O still overlaps requests (rate limiter, child-stream fan-out).
   - M9 stage 3 builds real, resource-aware concurrency inside a run.
6. **An API's rate limit is a budget shared by every caller.**
   - Splitting it statically (D2) wastes the shares of tables that finish early.
   - Uncoordinated calling (D1) finished fastest thanks to DUE's adaptive backoff, but drew 85 rejections. Some APIs penalise that (GitHub secondary limits, bans).
   - A live shared budget would reach close to the full 20 req/s with no rejections.
7. **A single large JSON response** dominates memory, as predicted. It needs either a budget check before parsing or streaming JSON.
8. Airflow on SQLite handled 25 concurrent tasks in this test. PostgreSQL is still Airflow's recommendation for production.

## Raw data
On the VM in `/opt/due/results/`:
- `<experiment>.jsonl`: per-table results.
- `mem-<experiment>.log`: memory samples.
- `api-<experiment>.json`: API counters.
- `history.json`: per-table peaks used by B.

The kit (synthetic API, project generator, wrapper, DAGs) is reproducible from the session scratchpad. It should move into the repo under `tools/airflow_lab/` when the Airflow helper is built.
