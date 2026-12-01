# ADR-012: Resource-aware execution (cost history, budgets, shared API limits)

**Status:** Accepted · 2026-12-01 · Extends ADR-003 (streaming memory) and ADR-010 (orchestrator export) · Revises NFR2 (plan Change 9)

## Context
- NFR2 promised "memory under 200 MB whatever the source size". ADR-003 made memory flat (it no longer grows with the data), which is the property that matters. But **one fixed number can't fit every deployment.** DUE runs on 256 MB functions, shared Airflow workers and large batch servers alike. The fixed number also failed in practice: Parquet on x86 Linux measured 206–209 MB.
- The Airflow experiment on the test VM ([2026-12-01](../experiments/2026-12-01-airflow-resources.md)) showed:
  1. **Memory per table varies about 6× (52–335 MB) but is stable from run to run**, so measured history predicts it well.
  2. **Table count doesn't decide resources; concurrency does**, along three axes: memory, CPU and API budget. On a 2-CPU machine CPU bound first. A memory-only pool ran 25 tables at once safely, but the biggest tables were CPU-starved.
  3. **A DUE process uses at most about one CPU core** (the GIL). Parallelism across cores comes from several processes, such as orchestrator tasks.
  4. **An API's rate limit is shared by every caller.** Parallel tasks that don't coordinate draw 429s (5% in the test). Some APIs penalise that. A static split of the limit wastes the shares of tables that finish early (+35% time).
  5. A single large JSON response dominates memory (329 MB for a 60 MB body).
- DUE is general-purpose. Users must not have to hand-tune five engine settings per environment. Every value must be detected, measured or derived (ADR-011).

## Decision
**1. Every run records each table's cost.** After each unit, DUE stores:
- peak resident memory (process RSS, sampled);
- CPU seconds;
- requests and 429s;
- wall time;
- records and bytes written.

They go in the run summary, the HTML report, `due runs`, OpenTelemetry metrics and the stream's state history (like `history` for volume today). That makes them **measured, versioned per table, and available to the next run and to orchestrators**.

**2. One memory budget per DUE process: `engine.memory: auto | <size>`.**
- **`auto`, the default:**
  - in a container, the cgroup memory limit (cgroup v2 `memory.max`, v1 `memory.limit_in_bytes`);
  - otherwise **`internal.resources.default_memory` (512 MB)**, because a share of RAM is unsafe on shared hosts such as Celery or LocalExecutor workers;
  - DUE logs which source it used.
- **Derived from the budget:** in-memory dedup keys, key-index rows, the Parquet row group, conversion batch rows and the internal concurrency cap. The existing `engine.*` settings stay as expert overrides.
- **Runtime guard:**
  - at `internal.resources.soft_ratio` of the budget, DUE adapts (spills earlier, uses smaller batches, starts no new unit);
  - at the budget, the unit **fails cleanly** with a clear message: staging is kept for resume, the lock is released, and the exit code is non-zero;
  - this never ends in an OS kill.
- **Large-response check:** a JSON body whose `Content-Length` would need more than the budget to parse is refused before parsing, with the options listed. Streaming JSON parsing is a follow-up.

**3. Resource-aware concurrency inside one `due run`.** Today units run strictly one at a time: `run.max_concurrency` was declared but never built (found 2026-12-01). This stage builds it. A unit starts only when:
- its expected memory (from history, else an estimate from format and page size) fits the remaining budget; and
- CPU-heavy units in flight stay within the process's single core.

`run.max_concurrency` becomes an upper bound, not a target.

**4. A machine-wide shared rate budget per API host: `rate_limit.scope: machine | process`, default `machine`.**
- DUE processes on the same machine share one token bucket per API host. It lives in a local state directory, uses a file lock and needs only the standard library.
- So parallel orchestrator tasks together stay within `requests_per_second`: no 429 storms and no wasted static shares. Adaptive server signals (`Retry-After`, `X-RateLimit-*`) feed the shared bucket.
- **Across machines** (Kubernetes pods, Celery workers on different hosts), coordination is out of scope for v1. The documented answer is an orchestrator pool per API. A lake-backed or external shared budget is a v2 candidate.

**5. Orchestrator integration.**
- **`due plan --json --capacity auto`** reports each table's cost in **slots** of a pool that represents the machine:
  - one slot is 1/`internal.resources.pool_slots` of both the usable memory and the CPU cores;
  - a table's slots are `ceil(max(memory need / usable memory, cpu need / cores) × pool_slots)`;
  - memory need is `measured peak × internal.resources.headroom`; CPU need is the measured cores used, at most 1;
  - tables without history get an estimate until their first run.

  This fits Airflow's one-pool-per-task model and needs no hand-tuning.
- **`due schedule export --to airflow`** (ADR-010) generates a DAG with **one task per table**, parent dependencies, `pool_slots` from `due plan`, and the pool size from the machine. Re-exporting picks up new measurements.

**New defaults (`defaults.yaml`):**

| Key | Value |
|---|---|
| `internal.resources.default_memory` | 512MB |
| `soft_ratio` | 0.85 |
| `headroom` | 1.25 |
| `pool_slots` | 100 |
| `sample_interval` | 1s |
| `rate_limit.scope` | machine |

All are measured or derived at run time where possible.

## Consequences
- **One knob (`engine.memory`, normally untouched), with sensible behaviour from 256 MB to many GB.** Expert settings remain.
- **NFR2 becomes testable per environment:** the perf tier asserts peak memory stays under the **budget given** (for example 256 MB and 1 GB, 1 and 4 tables). It runs on x86 Linux, ARM Linux and Windows, replacing the single fixed 200 MB assertion.
- **Orchestrators schedule from evidence, not guesses.** Light and heavy tables share a machine efficiently. Growth in a table shows up in its slots automatically.
- **Costs:**
  - sampling RSS and CPU adds a small overhead;
  - the machine-wide bucket adds a file lock per request batch;
  - small budgets run slower (earlier spilling, smaller Parquet row groups);
  - cross-machine API coordination waits for v2.
- **Spec additions** (`engine.memory`, `rate_limit.scope`) are additive and land **before** the spec freeze.

## Implementation notes
- **Stage 1, 2026-12-01:** cost recording, see the LLD's run-summary notes. On the test VM, DUE's own peak matched an external measurement exactly.
- **Stage 2, 2026-12-01: the budget.**
  - Module `due.resources`. The reference point for derived limits is the configuration the perf tier measured at 256 MB. Bounds keep tiny and huge budgets sensible: row group 4–128 MB, conversion batch 500–20,000 rows, maps 10k–5M keys.
  - The guard checks at page boundaries, so the hard ratio is 0.95, not 1.0. That leaves room for one page between checks, and in a container DUE stops before the kernel's OOM killer would.
  - **Measured with 1M records:**

    | Budget | Format | Windows | ARM Linux | x86 Linux (GitHub) |
    |---|---|---|---|---|
    | 256 MB | NDJSON | 106 MB | 98 MB | 106 MB |
    | 256 MB | Parquet | 156 MB | 178 MB | 210 MB |
    | 256 MB | incremental | 134 MB | 136 MB | 141 MB |
    | 1 GB | Parquet | 287 MB | 310 MB | 329 MB |

    The larger budget ran faster because it buffers more.
- **Stage 3, 2026-12-01: concurrency inside a run.**
  - `run.max_concurrency` had been declared but never built: units ran one at a time. Now streams and partitions run as parallel jobs. Each job is one partition's windows in order, admitted by `due.run.admission` against `max_concurrency`, the soft memory budget and about one core of CPU, using expected costs from recorded history.
  - Per-unit HTTP counters became per-task, and CPU is split fairly between overlapping units (`SharedCpu`, with `parallel` recorded in each unit's cost).
  - First runs are deliberately conservative: 64 MB and 0.5 core per table, and a Parquet table adds 4 × its row group, which is what it buffers.
    - Tests show 2 of 3 tables together on a first run, and all 3 once their history shows they mostly wait on the API.
    - With 4 Parquet tables at 256 MB, a flat 64 MB estimate let two run together and peaked at 211 MB on ARM (82%). Sizing by row group runs them one at a time at 178 MB, and two at a time at 1 GB.
  - One process can't use more than one core, so CPU-bound tables gain nothing from running together, and the policy holds them back. Spreading across cores is the orchestrator's job (stage 5).
- **Stage 4, 2026-12-01: the shared API rate limit.**
  - SQLite (standard library, with locking across processes) holds a GCRA schedule per API host on wall-clock time, so the limit is one schedule rather than N copies.
  - Retry-After holds are shared, and failures fall back to per-process limiting.
  - Three real processes against a 20 req/s API: 0 rejections shared, against 3 rejections with `scope: process`.
- **Stage 5, 2026-12-01: orchestrator slots and the Airflow DAG.**
  - The DAG doesn't run DUE at parse time, because Airflow parses DAG files every few seconds. Instead, a last task writes the slots file and the next parse reads it. Slots therefore follow the newest measurements one run later.
  - Each task's memory budget is set to the memory its slots stand for, so if a table grows past its reservation, DUE stops it cleanly rather than crowding its neighbours.
  - Verified on real Airflow 3.4.
  - Also fixed: the generated field reference rendered union types with a raw `|`. That broke 7 Markdown table rows (including `sources`). Unions now read "X or Y", and the type cell is escaped.
- **Stage 6, 2026-12-01: validated on Airflow.** See [the validation experiment](../experiments/2026-12-01-m9-airflow-validation.md). Every gate item is met: all tables committed within budget; measured slots took 309 s against 350 s for a fixed pool; the shared limit gave 0 rejections. Two decisions came out of it:
  - **Default burst = half the rate.** A client whose burst equals the API's bucket has no margin: the API's clock starts at the first, slower request, so later requests arrive early by its count. That gave exactly 2 rejections in 1,502 requests in every run. Half the rate (`internal.http.default_burst_ratio`) gave 0, at the same speed. An explicit `burst` is kept as given.
  - **CPU shares need a minimum run length.** Over a 0.1 s run, process start-up looks like a full core. Shares from runs shorter than `min_unit.wall` (10 s) are ignored, and the `min_unit.cpu` floor is used instead.
  - Accepted limitation: a CPU share measured while tasks compete includes that contention, so slots err slightly high, which is the safe side.
  - Slots follow measurements one DAG run later, because Airflow fixes `pool_slots` when it creates a run. The first two runs of a new DAG may therefore both use the first-run estimate.
