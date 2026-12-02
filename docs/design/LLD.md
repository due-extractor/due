# DUE: Low-Level Design (LLD)

<sub>DUE · by Abhishek Manjunatha</sub>

_Version 1.0 (**approved** 2026-11-27) · Reads with [HLD.md](HLD.md) and [SPEC_V1.md](SPEC_V1.md)_

---

## 1. Package layout

```
src/due/
  __init__.py            # __version__, run, arun, load_project, preview
  _brand.py              # BYLINE = "by Abhishek Manjunatha"; banner()/footer() helpers
  api.py
  errors.py              # §6
  cli/                   # typer app; one module per command group
  spec/                  # models.py (pydantic), loader.py, merge.py, templating.py, secrets/*.py
  run/                   # planner.py, runner.py, unit.py, context.py, results.py, windows.py
  sources/               # base.py, rest.py, graphql.py, soap.py, file.py, report.py, child.py
  http/                  # client.py, auth/*.py, ratelimit.py, retry.py, circuit.py, limits.py, conditional.py
  paginate/              # base.py + 7 strategies + hook.py
  decode/                # base.py, json.py, xml.py, csv.py, excel.py, parquet.py, text.py, archive.py, sniff.py
  process/               # selector.py, hooks.py (auth/paginate/parse only), metadata.py, cdc.py, dedup.py, deletes.py
  integrity/             # required.py, checks.py (reconcile, min_records, volume_collapse, rejected ratio), fields.py, pii.py
  defaults.yaml          # the ONLY place default values live (ADR-011)
  sink/                  # lakefs.py, writer.py, formats/*.py, commit.py, manifest.py, rejected.py, layout.py
  state/                 # store.py, lock.py, keyindex.py
  alert/                 # events.py, rules.py, throttle.py, channels/*.py, render.py
  observe/               # logging.py, redact.py, report.py (+ templates), metrics.py, lineage.py
  schedule/              # cron.py, windows_tasks.py, export/*.py
  ui/                    # app.py, routes/*.py, templates/*.html, static/ (htmx, alpine, css)
  doctor/                # checks/*.py (pagination, ordering, auth, ratelimit, selector)
  init/                  # from_url.py, from_curl.py, from_har.py, from_postman.py, from_openapi.py
```

**Dependency rule:** `cli`/`ui`/`api` → `run` → (`sources`, `process`, `integrity`, `sink`, `state`) → (`http`, `decode`, `paginate`) → `spec`/`errors`. Lower layers never import higher ones, and an import-linter contract in CI enforces this.

---

## 2. Core types

```python
# run/context.py
@dataclass(frozen=True)
class Window:
    id: str                    # e.g. "20261127T060000Z_20261127T061500Z" or "full@2026-11-27"
    start: datetime | int | None
    end: datetime | int | None
    kind: Literal["incremental", "full", "time_slice"]

@dataclass(frozen=True)
class WorkUnit:
    source: str
    stream: str
    partition: str | None      # slug, e.g. "repo=python__cpython"
    partition_values: Mapping[str, Any]
    window: Window
    attempt_id: str            # ULID; reused only when resuming
    resume_from: Checkpoint | None

@dataclass(frozen=True)
class RunPlan:
    run_id: str
    created_at: datetime
    profile: str
    spec_hashes: Mapping[str, str]      # source -> sha256 of resolved spec (secrets excluded)
    units: tuple[WorkUnit, ...]

@dataclass(frozen=True)
class RunContext:              # immutable, passed down the pipeline
    plan: RunPlan
    unit: WorkUnit
    stream_spec: StreamSpec
    source_spec: SourceSpec
    lake: LakeFS
    clock: Clock               # injectable for tests
    events: EventSink          # append-only, per unit

# Records are plain dicts end to end (fast, JSON-native).
Record = dict[str, Any]

@dataclass
class Page:
    request: Request           # httpx.Request
    response: Response         # status, headers, url
    body: bytes | Path         # Path when streamed to a temp file
    records: Iterable[Record] | AsyncIterable[Record]
    number: int
```

---

## 3. Extension protocols

```python
class Paginator(Protocol):
    name: ClassVar[str]
    def first(self, base: RequestSpec, ctx: RunContext) -> RequestSpec: ...
    def next(self, prev: RequestSpec, page: Page, n_records: int, ctx: RunContext) -> RequestSpec | None: ...
    def checkpoint(self) -> dict: ...            # serialisable resume token
    def restore(self, token: dict) -> None: ...
    resumable: ClassVar[bool]

class Source(Protocol):                          # rest, graphql, soap, file, report, child
    def pages(self, ctx: RunContext) -> AsyncIterator[Page]: ...

class Decoder(Protocol):
    formats: ClassVar[set[str]]
    def decode(self, body: bytes | Path, *, selector: Selector, opts: DecodeOpts) -> Iterator[Record]: ...

class AuthPlugin(Protocol):
    async def apply(self, request: Request, ctx: RunContext) -> Request: ...
    async def on_unauthorized(self, ctx: RunContext) -> bool: ...   # True = refreshed, retry once

class Format(Protocol):                          # ndjson, csv, parquet, avro
    extension: ClassVar[str]
    def open(self, fh: BinaryIO, schema_hint: SchemaHint | None, compression: str) -> FormatWriter: ...

class FormatWriter(Protocol):
    def write_batch(self, records: list[Record]) -> None: ...
    def close(self) -> PartInfo: ...             # rows, bytes, sha256

class Channel(Protocol):                         # slack, teams, email, gchat, discord, pagerduty, webhook
    type: ClassVar[str]
    async def send(self, alert: Alert) -> None: ...

class LakeFS(Protocol):                          # ADR-005
    def open(self, path: str, mode: str) -> BinaryIO: ...
    def exists(self, path: str) -> bool: ...
    def ls(self, prefix: str) -> list[str]: ...
    def read_json(self, path: str) -> tuple[dict, Version] | None: ...
    def put_if_absent(self, path: str, data: bytes) -> Version: ...           # raises PreconditionFailed
    def put_if_match(self, path: str, data: bytes, version: Version) -> Version: ...
    def publish(self, src_prefix: str, dst_prefix: str) -> None: ...          # rename or copy+delete
    def delete_prefix(self, prefix: str) -> None: ...
```

### Hook signatures (user code in `hooks/*.py`, sync or async)
```python
def sign(request: httpx.Request, ctx: HookContext) -> httpx.Request: ...                  # auth: hook
def next_request(prev: RequestSpec, page: Page, ctx: HookContext) -> RequestSpec | None: ...  # paginate: hook
def parse(body: bytes, ctx: HookContext) -> Iterable[dict]: ...                           # decode: hook
```
**There are no transform hooks:** DUE is EL only. Hooks exist solely to *read* an API.
`HookContext` is a read-only view: window, partition, state cursor, vars, a logger, and `secret(name)`.

---

## 4. Key algorithms

### 4.1 Planner: windows
```
for each selected (source, stream, partition):
    st = state.read(partition)            # may be None
    if stream.incremental:
        lo = (st.watermark - lookback) if st else incremental.start
        hi = clock.now() - safety_lag      # cursor_type int → hi = None (open), see note
        if window_size: split [lo, hi) into slices of window_size  → kind=time_slice
        else: one window [lo, hi)
        skip if lo >= hi
    else:
        grain = full_refresh.grain         # day|hour|run
        window = Window(id=f"full@{bucket(now, grain)}", kind="full")
    window.seq = st.next_seq if new window else existing window's seq   # monotonic per partition (R1-01)
    pending = uncommitted attempt for same window in staging?   → resume_from = its checkpoint
order units: parents before children (child streams depend on the parent unit of the same run, R1-07)
emit RunPlan; persist to <root>/_due/runs/<run_id>.json BEFORE executing
```
**The watermark never moves backwards.** `state.advance` only raises it, to `max(current, new)`. Re-running or backfilling an old window replaces that window's data, leaves the watermark alone, and doesn't trigger re-extraction of later windows.
**Note on integer cursors (ids):** the upper bound can't come from the clock. The window is `[watermark, +∞)`, and its id is frozen as `id>=<watermark>@<run_id>`. A rerun replays the same lower bound. The client-side upper bound becomes the max cursor seen in the attempt, which is recorded in the manifest, so a rerun filters to that same maximum.

### 4.2 Work unit execution
```
async def execute(unit):
    pager = make_paginator(); pager.restore(unit.resume_from) if resumable
    writer = PartWriter(staging/<attempt>, format, limits)
    seen = AttemptDedup(spill_threshold)                     # key → hash, spills to SQLite (ADR-003)
    idx  = KeyIndex.load(partition, before_seq=unit.window.seq) if incremental else None   # G4, R1-01
    async for page in source.pages(ctx):            # http retry/ratelimit/limits inside
        for raw in decoder.decode(page.body, selector):     # unparseable → rejected (reason=decode)
            # 1. required fields: key + cursor must exist (always-on integrity)
            key, cur = pk(raw), cursor(raw)
            if key is MISSING or (incremental and cur is MISSING):
                rejected.write(pii.apply(raw), reason="missing_key_or_cursor"); continue
            if incremental and not cdc.in_window(cur, unit.window): continue   # out-of-window: not counted
            # 2. land as returned: metadata + PII only (EL, no transforms)
            rec = metadata.add(raw, ctx, cursor=cur)   # _due_* incl. _due_cursor (R1-03)
            rec = pii.apply(rec)                       # before anything is written
            rec["_due_hash"] = canonical_sha256(payload(rec))
            fields.observe(rec)                        # observed field paths/types → manifest (informational)
            # 3. dedup (streaming-safe, R1-03)
            prev = seen.get(key)
            if prev == rec["_due_hash"]: continue                  # exact duplicate inside the attempt
            op = "update" if prev else (idx.classify(key, rec["_due_hash"]) if idx else "insert")
            if op == "skip": continue                              # exact duplicate from the lookback overlap
            seen.put(key, rec["_due_hash"]); rec["_due_op"] = op
            writer.write(rec)                       # flush part on rollover → checkpoint(pager, seen)
    parts = writer.close()
    result = integrity.evaluate(stats, pager.reported_total, history)   # §4.8; fail → IntegrityFailed (no commit)
    commit(unit, parts, stats, new_watermark, idx.updated())     # §4.3
```

### 4.3 Commit (ADR-002)
```
def commit(unit, parts, stats, wm, keyindex):
    m = Manifest(unit, parts, stats, status="staged"); lake.put_if_absent(manifests/att.json, m)
    ptr, ver = lake.read_json(current/<p>/<win>.json) or (None, ABSENT)
    if ptr and order == gap_first: lake.publish(data/.../att=<old>, trash/<old>)
    lake.publish(staging/<att>, data/dt=../win=<win>/att=<att>)
    if ptr and order == dup_first: lake.publish(data/.../att=<old>, trash/<old>)
    lake.put_if_match(current/<p>/<win>.json, {"attempt": att, ...}, ver)   # conflict → abort (another writer)
    lake.write(manifests/att.json, m.with(status="committed")); mark old superseded
    keyindex.replace_seq(unit.window.seq, entries_of_this_attempt)           # before state (R1-01)
    st, sver = state.read(partition)                                         # one file per partition (R1-04)
    lake.put_if_match(state/<p>.json, st.advance(unit, wm, att), sver)      # watermark = max(old, wm)

recovery on next run (under lock):
    for each pointer whose attempt is newer than state.windows[win]: roll state forward from manifest
    for each staging/<att> with no pointer and older than lock ttl: if resumable & same window → resume, else GC
```

### 4.4 Lookback key index (G4)
- **Location:** `_due/keys/<partition>/recent.ndjson.gz`, with rows `{k: <pk-json>, h: <sha256-16>, c: <cursor>, s: <window seq>}`.
- **Only entries landed by *earlier* windows count (`s < unit.window.seq`).** This is what makes reruns safe (R1-01). Re-running window *W* ignores *W*'s own earlier entries. Otherwise every record would look like an exact duplicate, the rerun would land nothing, and it would replace the good attempt with an empty one.
- **On commit,** `replace_seq(W, entries)` drops all entries with `s = W` and adds the new attempt's entries.
- **Pruning on load:** rows with `c < latest_window.start − lookback` are dropped, so the index only covers the overlap.
- **Classification:**
  - key missing: `insert`
  - hash differs: `update`
  - hash equal: `skip` (an exact duplicate from the overlap)
- **Memory:** the index is loaded into memory up to `keyindex_memory_rows` (default 200k since 1.0 hardening; it was 500k), and into a temp SQLite file beyond that, which keeps NFR2. Above `keyindex_max_rows` (default 20M), DUE adds a run warning with the index size and the current lookback, recommending a smaller one (built 2026-12-02). The run still completes, because the index spills to disk.
- **Backfills (`due backfill`) also check the lake itself** (changed 2026-11-28, Fix F3).
  - The lookback index only covers the recent overlap, so before extracting, a backfill window loads the `_due_hash` of every record in the other *current* windows it overlaps.
  - It excludes its own window (R1-01) and snapshot windows.
  - A record identical to a stored one is skipped. A known key with new content is landed as `update`.
  - A backfill therefore never re-lands data that's already in the lake (G2).
  - Cost: one read of the overlapping windows per backfill unit.
- **The index applies only to incremental streams.** Full-refresh windows always land complete snapshots (R1-05).

### 4.5 Delete detection (R1-06)
- **At `deletes.every`, the planner adds a separate `snapshot@<date>` unit** next to the normal incremental window. It requests the full dataset (no `since` parameter) but **writes only tombstones**: it collects the key set, compares it with the previous snapshot's key set (`keys/<partition>/snapshot-<seq>.ndjson.gz`), and lands `{pk…, _due_op: "delete", _due_cursor: <snapshot time>}` for missing keys. Unchanged records are *not* re-landed, so a weekly snapshot never duplicates the table.
- The first snapshot has nothing to compare with, so it only stores its key set.
- `due plan` and `due doctor` show the extra request cost of the snapshot pass.

### 4.5a The `latest` view (R1-03, R1-05)
- **Incremental streams:** one row per key with the highest `(_due_cursor, _due_extracted_at)` across all *current* attempts. Keys whose newest row is `_due_op = delete` are excluded.
- **Full-refresh streams:** all rows of the most recent committed window.
- `due query --latest` and `due.read_latest()` implement this, and the user guide documents equivalent SQL for Spark, BigQuery and Snowflake.

### 4.5b Child streams (R1-07)
- **Ordering:** if the parent is selected in the same run, its unit runs first. The child then consumes the records the parent **committed in this run**, read back from the parent's current attempt, so a failed parent means a skipped child.
- **Parent not selected:** the child reads the parent's `latest` view.
- **Child windows:** the child gets one window per parent window, with `id = <parent window id>`. Reruns therefore stay aligned with the parent.

### 4.6 Lease lock
```
acquire(stream):
    body = {owner: host:pid, run_id, acquired_at, expires_at: now+ttl}
    try put_if_absent(lock.json, body) → ok
    except PreconditionFailed:
        cur, ver = read_json(lock.json)
        if cur.expires_at < now: put_if_match(lock.json, body, ver) → ok (takeover, event lock.stale_taken)
        elif mode == skip: emit lock.skipped; return None
        else: poll every 5s until wait_timeout → LockTimeout
heartbeat: renew every ttl/3 via put_if_match; failure to renew → cancel unit (no commit)
release: delete lock.json if owner matches
```

### 4.7 Rate limiter and retry
- **Token bucket** per host, using `requests_per_second` and `burst`. An unset `burst` is `ceil(rate × internal.http.default_burst_ratio)` (0.5, at least 1): a burst equal to the API's own bucket leaves no margin for a slow first connection, and the test VM saw 2 rejections in 1,502 requests that way (0 at half).
- **Adaptive mode:**
  - When `X-RateLimit-Remaining` drops below 5% of the limit, DUE pauses until `X-RateLimit-Reset`.
  - `Retry-After` (seconds or an HTTP date) always wins.
  - The body `backoff_field` holds new requests for that many seconds.
- **Retry (as built in M2):** capped exponential backoff, `base = min(max, initial × multiplier^(n−1))`, with jitter `full` = random(0, base), `equal` = base/2 + random(0, base/2), or `none` = base. A server `Retry-After` raises the wait to at least that value, capped by `internal.http.retry_after_max` (15m). **When the server asks for more than that** (via `Retry-After`, or `X-RateLimit-Remaining: 0` with a far `X-RateLimit-Reset`), the request fails at once with `RateLimitedError`. The message gives the requested wait and the UTC time to run again. The adaptive limiter doesn't hold for such a wait either. Waiting the capped time and asking again couldn't succeed, and it kept runs busy for hours (found in 1.0 hardening: NASA's `DEMO_KEY` asked for 5h 45m). In adaptive mode the rate limiter's hold and the backoff overlap rather than add up. HTTP 429 doesn't count towards the circuit breaker. Only errors classified as retryable are retried (§6). Every attempt counts against `limits.max_requests`.
- **Circuit breaker:** after N consecutive failures per host, the circuit opens and requests fail fast for the cooldown. Then it goes half-open and tries one request.
- **Stream attempts (`retry.stream_attempts`, retry layer 3; built 2026-12-02):**
  - When a unit fails with `TransientHTTPError` (request retries used up) or `CircuitOpenError`, `_RunContext._execute` runs the whole unit again, up to `stream_attempts` times in all (default 2).
  - It first waits `max(backoff.max, the circuit's remaining cooldown)`, renewing the lock before and after.
  - A resumable stream continues the failed attempt from its last page checkpoint (G6), so finished pages aren't fetched again. Otherwise the failed attempt's staging is deleted and the unit starts fresh.
  - Other failures (4xx, auth, config, integrity, memory budget, `RateLimitedError`, safety limits) are not retried: trying again can't fix them.
  - Each retry adds a run warning (attempt, error, wait, and whether it resumes), and the unit's `attempts` is recorded in the run summary.

### 4.8 Integrity evaluation (after the unit, before commit)
| Check | Computation | Event on breach |
|---|---|---|
| `reconcile_total` | `fetched` (records returned by the API in the window, before dedup and overlap skip) compared with the API's reported total, the last value seen at `total_path`. Passes when `\|fetched − total\| ≤ tolerance` | `integrity.failed` / `integrity.warned` |
| `min_records` | `fetched < value` | same |
| `volume_collapse` | `fetched < min_ratio × median(fetched of the last lookback_runs committed attempts)`. Skipped (with an info event) when there are fewer than 3 runs of history | `volume.collapsed` |
| `max_rejected_ratio` | `rejected / (fetched + rejected) > value` | `records.rejected` + integrity event |

- **Pagination loops** (`PaginationLoop`) and missing key or cursor fields are detected inline (§4.2), not here.
- **A `fail` result** blocks the commit. The staged attempt is discarded, the previous data stays current, and the state doesn't move. The unit reports `failed` with the check's message (exit code 1).
- **Totals:** the API's total is read from the last page of each pagination sequence, using `reconcile_total.path`, else the paginator's `total_path`, else `total_pages_path`. Child streams sum the totals across parents. Page totals are compared with pages fetched.
- **History:** `volume_collapse` uses the `fetched` counts of recent committed attempts, kept in the partition's state file (`history`, capped at `internal.lake.history_runs_kept`).
- **Results:** the results go into the manifest (`integrity`), the unit result and the run summary, together with the unit's events.

### 4.8a PII detection (SPEC §3.7)
- **Order:** explicit `pii.fields` rules run first. Detection then scans the remaining string values, including those in nested objects and lists.
- **Detectors:** the patterns live in `defaults.yaml` under `internal.pii.detectors`.
  - `email` and `token` *search* inside a value, because free text leaks too.
  - `phone`, `card` and `ip` must match the *whole* value, with extra checks: digit counts; bare digit strings and IP addresses are never phones; cards need a known prefix and a valid Luhn checksum.
  - `email` ignores hits inside URLs and file-extension "domains" such as `logo@2x.png`.
- **Flagging:** a matching value gets `pii.default_action`. Its field is flagged, so every later value of that field in the unit gets the same action, and one `pii.detected` event is raised.
- **Resume:** flagged fields are stored in the resume checkpoint.
- **Key fields:** on `primary_key` and `cursor_field` paths, `mask` and `drop` become `hash`, so keys stay distinct and stable.
- **Empty salt:** hashing with an empty salt raises `pii.unsalted`.

### 4.9 Observed fields and output schema (no registry, no drift alerts)
- **Field observation:** while landing records, DUE collects the field paths and their JSON types (null, bool, int, float, string, object, array) into the manifest's `fields` list. It's purely informational for downstream tools, with no comparison, versioning or alerts.
- **Parquet and Avro schemas** are inferred per attempt, from the first batch, widening types as later batches arrive (int → float → string). If a field's type can't be reconciled within one attempt, it is written as a string column and the coercion is recorded in the manifest.
- **NDJSON and CSV** need no schema. CSV columns are the union of the observed fields, with nested values JSON-encoded.

---

## 5. File formats (in the lake)

**State `state/<partition>.json`** (one file per partition, so parallel partitions never conflict; `_default.json` when there's no matrix; R1-04)
```json
{"format": 1, "stream": "issues", "partition": "repo=python__cpython", "generation": 42,
 "watermark": "2026-11-27T06:00:00Z", "cursor_type": "iso8601", "next_seq": 318,
 "windows": {"20261127T050000Z_20261127T060000Z": {"seq": 317, "attempt": "01JD…"}},
 "last_snapshot": {"seq": 290, "at": "2026-11-23T06:00:00Z"}, "updated_at": "…"}
```
`windows` keeps only the last `lookback`-overlapping windows. Older entries are pruned, and their pointers remain the record of truth.
**Pointer `current/<p>/<window_id>.json`**
```json
{"format": 1, "window": "…", "attempt": "01JD…", "committed_at": "…", "path": "data/dt=2026-11-27/p=…/win=…/att=01JD…/"}
```
**Manifest `manifests/<attempt_id>.json`**
```json
{"format": 1, "attempt_id": "01JD…", "run_id": "01JD…", "status": "committed",
 "source": "github", "stream": "issues", "partition": "repo=python__cpython",
 "window": {"id": "…", "start": "…", "end": "…", "kind": "incremental"},
 "spec_hash": "sha256:…", "due_version": "0.3.0",
 "files": [{"path": "part-00000.parquet", "rows": 100000, "bytes": 18234567, "sha256": "…"}],
 "counts": {"fetched": 100231, "written": 100000, "inserted": 912, "updated": 88, "skipped_overlap": 231,
            "deduped": 0, "rejected": 0, "deleted": 0, "requests": 1003, "pages": 1003},
 "watermark": {"before": "…", "after": "…"},
 "checkpoint": {"part": 0, "paginator": {"url": "…"}},
 "integrity": [{"check": "reconcile_total", "status": "pass", "observed": 100231, "expected": 100231}],
 "fields": [{"path": "id", "type": "int"}, {"path": "user.login", "type": "string"}], "coercions": [],
 "supersedes": null, "superseded_by": null,
 "timings": {"started": "…", "finished": "…"}}
```
**Lock `lock.json`:** `{"format":1,"owner":"host:1234","run_id":"…","acquired_at":"…","expires_at":"…"}`

**Run summary `<root>/_due/runs/<run_id>.json`:** the RunPlan, per-unit results (manifest refs and errors), events, exit code and the DUE version.

**Orchestrator slots (M9 stage 5, ADR-012 §5):**
- **Capacity:** `due.devx.slots.detect_capacity()` returns usable memory (cgroup limit, else `MemAvailable` or `GlobalMemoryStatusEx`, else total; minus `capacity_reserve`) and cores (`process_cpu_count`, capped by cgroup `cpu.max`). `parse_capacity()` also accepts `memory=…,cpus=…`.
- **Slots per table:** `table_needs()` reads every partition state's `history[].cost` through `admission.expected` with `base_bytes=0`, since a task is a whole process.
  - Memory need is the worst peak × `headroom`; first-run estimates add `process_base`.
  - CPU need is the worst cpu_s / wall_s.
  - Slots are `ceil(max(mem/memory, cpu/cores) × pool_slots)`, from 1 to pool_slots.
  - `slot_memory()` turns slots back into the task's DUE budget (at least `min_memory`).
- **`due plan --json`** emits `{capacity, pool_slots, tables:[{table, slots, memory_mb, budget_mb, cpu, basis, after}]}`. Without `--json`, the plan table is followed by a slots table.
- **`due schedule export --to airflow`** (`due.devx.airflow`) bakes that JSON into the DAG as `EXPORTED`, and reads `<dag>.slots.json` beside it when present. Tasks run `<due> run <table> --project <path>` with `pool`, `pool_slots`, `env` (`DUE__ENGINE__MEMORY`) and `append_env`. A final `refresh_slots` task (`trigger_rule=all_done`) runs `due plan --json -o <slots file>`. The pool must be created once (the CLI prints the command).

**Shared API rate limit (M9 stage 4, ADR-012 §4):**
- **Setup:** with `rate_limit.scope: machine` (the default), `HttpClient` gives its `RateLimiter` a `due.http.shared_rate.SharedSlots` for its host, `scheme://netloc` of `base_url`.
- **Each request:** `acquire()` reserves a slot in `rate-slots.sqlite`, under `DUE_STATE_DIR` or `~/.cache/due`. The table is `slots(host, tat, hold)`, written in a `BEGIN IMMEDIATE` transaction in WAL mode, with a busy timeout of `internal.http.shared_rate_lock_timeout`.
  - It uses GCRA on wall-clock time: `start = max(now, hold, tat − (burst−1)/rate)` and `tat = max(tat, start) + 1/rate`.
  - The caller sleeps `start − now`, combined with any local hold.
- **Holds:** `hold()` also writes `hold = max(hold, until)`, so a server back-off seen by one process applies to all.
- **Failures:** "locked" and "busy" errors are transient. They're retried with a jittered `shared_rate_retry_pause`, up to the lock timeout, when opening (switching to WAL can't always wait for other processes) and when reserving. Any other or persistent SQLite error switches that limiter back to the per-process token bucket, with a warning.
- **Scope:** coordination is per machine and per user; processes on different hosts aren't coordinated (v2).

**Concurrency inside a run (M9 stage 3, ADR-012 §3):**
- **Jobs:** `run_project` opens one `HttpClient` per source, so a source's rate limiter and circuit are shared by its streams. `_RunContext.run_streams` schedules **jobs**: one partition's windows of one stream, run in order by their own `UnitRunner`.
- **Preparing a stream:** once the streams it reads from (parent, matrix_from) are done, the stream is prepared: lock, recover, plan, adopt resumable attempts, read parents. Preparing doesn't count against concurrency, since it may wait on another process's lock. The stream's lock is held until its last job ends.
- **Admission:** `due.run.admission.Admission.why_not` admits a job when all of these hold:
  - fewer than `run.max_concurrency` jobs are running;
  - memory is below the soft ratio;
  - the projected memory fits: current RSS, or the baseline plus the running jobs' expected memory if larger, plus this job's expected memory, stays under the soft budget;
  - the expected CPU of the running jobs plus this one stays within `internal.resources.max_cpu` (1 core: the GIL).

  A job always starts when nothing is running. Admission is re-checked every `sample_interval`.
- **Expected cost:** `expected()` takes the worst recorded run from the partition states' `history[].cost`: memory above the baseline, and `cpu_s / wall_s` from runs of at least `min_unit.wall` (10 s; shorter runs are mostly process start-up, so the `min_unit.cpu` floor is used). Tables that have never run get `internal.resources.new_unit` (64 MB, 0.5 core), so first runs are conservative and later runs use evidence.
- **Per-unit HTTP counters:** `HttpClient.limits` is a per-task context variable, so parallel units on one client never mix their counts.
- **CPU attribution:** `SharedCpu` splits process CPU equally among the units active in each interval (exact between events). Each unit's cost carries `parallel`, the most units that ran alongside it. When `parallel` > 1, `peak_mb` is the process's and is shared.
- **Results** are reported in plan order (stream order, then window order).
- **On an unexpected error** (such as a crash-test fault), the scheduler cancels the other jobs, releases every lock and re-raises.

**Memory budget (M9 stage 2, ADR-012 §2):**
- **Resolving it:** `due.resources.resolve(engine)` runs once per run, using `engine.memory`, or `container_limit()` (cgroup v2 `memory.max`, v1 `memory.limit_in_bytes`, ignoring the no-limit sentinel and values ≥ RAM), or `internal.resources.default_memory`.
- **Derived limits:** dedup keys, key-index rows, Parquet row group and conversion batch rows scale linearly from `internal.resources.reference` (measured at `reference_memory`, 256 MB), within `bounds`. Engine settings set to a number override them.
- **Where it shows:** the run summary and `RunResult` carry `budget`, and `due run` prints it with the run's peak.
- **Enforcement:** each unit gets a `Guard`, published in the `due.resources.ACTIVE` context variable for decoders and child tasks. At every page boundary, `Guard.check()`:
  - at `soft_ratio` (0.85), moves the unit's `SpillMap`s to disk once (`spill_now`);
  - at `hard_ratio` (0.95), raises `MemoryBudgetExceeded`: the unit fails, staging is kept for resume, and the lock is released.
- **Large responses:** before parsing any JSON body (`sources._json_body`, `decode.formats`), `check_parse(len(body))` refuses one whose estimated parse cost (size × `json_parse_factor`) won't fit.
- **macOS:** it reports no current RSS, so the guard is advisory there; peaks are still recorded.

**Cost (M9 stage 1, ADR-012 §1):**
- **Fields:** every unit result has `cost: {peak_mb, cpu_s, wall_s, requests, throttled}`.
- **Measurement:** `due.run.cost.CostMeter` samples resident memory every `internal.resources.sample_interval`, and the OS peak counter catches spikes between samples. CPU is the process CPU time. Requests and 429s come from the unit's `LimitTracker`.
- **Where it's kept:**
  - **failed and limited units** keep their cost;
  - the **committed manifest** records it as `cost`, so a state roll-forward after a crash keeps it;
  - each **state `history` entry** stores it, so later runs and orchestrators can read what the table needed;
  - the **run summary** has a run-level `cost`: the process meter, at least the highest unit peak, and totals of requests and 429s.
- **Where it's shown:** `due runs` (peak MB, time), the HTML report (peak tile; per-unit memory, CPU, time, requests (429)) and OTel (`due.unit.peak_memory`, `due.unit.cpu_time`, `due.http.requests`, `due.http.throttled`).
- **Accuracy:** units run one at a time within a process, so a unit's figures are its own. On the test VM they matched an external measurement of the process exactly.

**Event (also the alert input and the log record):**
```json
{"ts": "…", "event": "integrity.failed", "severity": "error", "run_id": "…", "source": "github", "stream": "issues",
 "partition": "…", "message": "reconcile_total: fetched 9,800 ≠ API total 10,000", "data": {"check": "reconcile_total", "observed": 9800, "expected": 10000}}
```
**Event types:**
- run: `run.started`, `run.succeeded`, `run.failed`
- stream: `stream.failed`
- integrity: `integrity.warned`, `integrity.failed`, `volume.collapsed`, `records.rejected`
- requests: `limit.exceeded`, `page.poisoned`, `circuit.opened`
- locks: `lock.skipped`, `lock.stale_taken`
- commits: `commit.superseded`
- PII: `pii.detected` (a PII-looking field had no explicit rule, so the default action was applied), `pii.unsalted` (values were hashed with an empty salt)

**Delivery (M6):**
- Alert rules route events to channels. Each channel receives one grouped message per run.
- `throttle` holds back an identical alert (rule, event, stream, partition, check or field). The stamps live in `_due/alerts/throttle.json` in the project lake.
- Delivery failures become run warnings and never change the exit code.
- Settings live in `internal.observe` in defaults.yaml: timeouts, message size limits per channel, the PagerDuty URL, file locations and OpenLineage constants.

---

## 5a. Defaults and configuration (ADR-011)
- **`src/due/defaults.yaml` is the single source of every default:** timeouts, retry counts, backoff, part sizes, memory thresholds, lock TTLs, integrity defaults, PII detectors, ports and so on.
- At load it is the lowest layer of the precedence: defaults, then project, then profile, then source, then stream, then environment, then CLI.
- `due config show [--effective source.stream]` prints the merged value of every setting and where it came from.
- **Code reads settings only through the typed `Settings` model,** and never contains literals for them.
- **CI enforcement:** a custom lint step fails on numeric literals in timing, size or limit contexts, and on URL or path literals in `src/due/**`. The only exemptions are an allow-list of protocol modules (HTTP status semantics, file-format magic bytes) and `_brand.py`.

---

## 6. Error taxonomy (`due/errors.py`)

| Class | Retryable | Raised by | Default handling |
|---|---|---|---|
| `TransientHTTPError` (timeout, connect, 408, 429, 5xx) | yes (request layer) | http | retry, then `StreamFailed` |
| `AuthError` (401/403) | one refresh | http/auth | refresh once, then fatal for the stream |
| `ClientHTTPError` (other 4xx) | no | http | fatal for the stream |
| `DecodeError` | yes (page layer: `internal.extract.page_decode_attempts`, 3 tries in all, backoff between) | decode | then `on_poison_page` |
| `RecordRejected` (unparseable, missing key or cursor) | — | decode / integrity.required | record goes to `_rejected/` with the reason |
| `IntegrityFailed` | no | integrity.checks | no commit, `integrity.failed` |
| `LimitExceeded` | no | http.limits | stop the unit, no commit, exit 3 |
| `PaginationLoop` | no | paginate | fatal for the stream (D2 guard) |
| `LockTimeout` / `LockLost` | no | state.lock | fatal for the stream, no commit |
| `CommitConflict` | no | sink.commit | abort the unit, leave state untouched |
| `ConfigError` / `SecretError` | no | spec | exit 2 before any work |
| `MissingExtra` | no | anywhere | exit 2 with the `pipx inject` hint |

Every error carries `source`, `stream`, `partition`, `attempt_id` and a redacted `request` summary (method, URL without secrets, status).

**Poison pages (built 2026-12-02):** `StreamExtractor._paginate` fetches a page that raises `DecodeError` again, up to `page_decode_attempts` times, waiting `retry.backoff` between tries.
- **`on_poison_page: fail`** (default): the unit fails with the page number, the tries and the redacted URL. It isn't retried as a whole stream, because the same page would fail again.
- **`skip`:** the page becomes a `Poisoned` marker (URL, status, reason, tries, and the redacted raw body; a download keeps its first `download_chunk_bytes`).
  - The runner writes one `_rejected/` record (`_due_reject_reason`, `_due_page_url`, `_due_page_status`, `_due_raw`) through the PII guard.
  - It counts `poisoned_pages` and adds a `page.poisoned` event (error level, so it raises an alert).
  - Paging continues through the paginator's `skip()`: page number + 1, or offset + limit. With no paging, or a time-window slice, the sequence just ends.
  - Cursor, next-URL, Link-header and hook paging take their next request from the page body, so they can't skip. `due validate` rejects `skip` for them, at the stream's `paginate` line.

---

## 7. CLI

| Command | Purpose |
|---|---|
| `due init [--from-url U \| --from-curl "…" \| --from-har F \| --from-postman F \| --from-openapi U]` | Create a project or source with the wizard |
| `due validate [source]` | Schema, secrets and reference checks |
| `due migrate [--check]` | Upgrade spec files to the current `spec_version`, keeping comments (`--check`: change nothing, exit 1 if any file needs it) |
| `due doctor [source.stream]` | Live checks: auth, selector, pagination termination, overlap, ordering stability, rate headroom |
| `due plan [selection]` | Show units, windows and estimated requests, time and quota |
| `due preview source.stream [-n 50]` | Fetch and show records in the terminal, writing nothing |
| `due discover source.stream` | List the fields found, and suggest `primary_key`, `cursor_field` and PII rules |
| `due run [selection] [--profile P] [--full-refresh] [--dry-run]` | Execute |
| `due backfill source.stream --from D --to D` | Plan explicit windows (replaces any existing windows) |
| `due retry <run_id> [--all]` | Re-run the failed units (or all units) with their frozen windows |
| `due test [record\|replay] source.stream` | Record a cassette, or replay it with assertions |
| `due runs [--limit]` / `due report <run_id> [--open]` | Run history / HTML report |
| `due state show\|set\|reset source.stream[:partition]` | Inspect or rewind watermarks (with confirmation) |
| `due query "SQL" [--latest]` | DuckDB over the lake. Views are `<source>__<stream>` and `<source>__<stream>__latest` |
| `due diff <run_a> <run_b> [stream]` | Row-level differences between attempts (added, removed, changed keys) |
| `due prune [--dry-run]` | Apply the retention policy, and garbage-collect orphans and trash |
| `due unlock source.stream` | Force-release a lock (with confirmation) |
| `due schedule add\|list\|remove\|export` | Scheduling (ADR-010) |
| `due ui [--port 8765]` | Local web UI |
| `due spec fields [path] [--kind project\|source\|stream] [--format table\|markdown]` | Field catalog: `*` mandatory / optional (with default) / conditional, type, rule, description (Change 7) |
| `due spec schema [--kind project\|source]` | JSON Schema for editors; `required` lists only true-mandatory fields |
| `due config show [--effective source.stream]` | Merged settings with their origin (defaults, project, profile, …) |
| `due --version` | `DUE x.y.z · by Abhishek Manjunatha` |

**M7 implementation notes:**
- The developer commands live in `due.devx` and `due.cli.devx`.
- Cassettes are JSON. They store responses with credentials redacted and the project's PII policy applied, plus the expected results. Replay runs at the recording time.
- `due query` views read only current attempts.
- `due schedule` manages only entries between DUE's markers, or under the `\DUE\` task folder.

**Selection syntax:** `github`, `github.issues`, `github.issues:repo=python__cpython`, `tag:daily`.

**Global options:** `--project DIR`, `--profile`, `--log-format`, `-v`/`-q`, `--no-color`.

---

## 8. Python API
```python
import due
result = due.run(project=".", select=["github.issues"], profile="prod")       # sync
result = await due.arun(...)                                                   # async
proj   = due.load_project(".", profile="dev")
rows   = due.preview(proj, "github.issues", limit=20)
df     = due.read_latest(proj, "github.issues")        # needs [query]; returns DuckDB relation
result.ok, result.exit_code, result.units, result.events, result.report_path
```

---

## 9. UI HTTP API (localhost only, session token required)
**M8 implementation notes:**
- The UI lives in `due.ui`: `app` (factory), `security` (LocalOnly ASGI guard), `pages` (HTML routes), `api` (the JSON table below), `drafts` (wizard model), `jobs` (background runs), `settings` (ruamel edits) and `state`, plus `templates/` and `static/` (with htmx and Alpine vendored).
- Live progress comes from `run_project(progress=...)` and is streamed at `GET /jobs/{id}/events` (and `/api/jobs/{id}/events`).
- `POST /api/runs` returns a job id. `GET /api/runs/{id}` accepts a job id or a run id.
- Forms are url-encoded and parsed without `python-multipart`.

| Method + path | Engine call |
|---|---|
| `GET /api/project` | `load_project` |
| `GET/PUT /api/sources/{name}` | read / validate + round-trip write |
| `POST /api/probe` | one request with given auth/headers → status, headers, body sample |
| `POST /api/preview` | `preview(stream, limit)` |
| `POST /api/doctor` | `doctor(stream)` |
| `POST /api/plan` | `plan(selection)` |
| `POST /api/runs` | start `run` in a background task; `GET /api/runs/{id}/events` (SSE) streams progress |
| `GET /api/runs`, `GET /api/runs/{id}` | run history, summary, report |
| `GET/POST/DELETE /api/schedules` | schedule functions |
| `POST /api/secrets` | write to the OS keyring (never to YAML) |

---

## 10. Testing hooks built into the design
- **`Clock` and `LakeFS` are injectable.** Tests use a frozen clock and `memory://`.
- **Fault injection:** `DUE_FAULTS="commit.after_publish:kill,http.page:3:503"` is honored only when `DUE_TESTING=1`. This drives the G1–G7 kill-at-every-step suite.
- **Cassettes** (`due test`) record request and response pairs with secrets scrubbed, stored as `tests/cassettes/<source>/<stream>.yaml`. Replay matches on method, path, sorted query and body hash.
