# DUE: High-Level Design (HLD)

<sub>DUE · by Abhishek Manjunatha</sub>

_Version 1.0 (**approved** 2026-11-27) · Scope baseline: [DUE_PLAN.md](../DUE_PLAN.md) §4_

Companion documents: [LLD.md](LLD.md) (interfaces and formats) · [SPEC_V1.md](SPEC_V1.md) (spec reference) · [UI_WIREFRAMES.md](UI_WIREFRAMES.md) · [ADRs](../adr/README.md)

---

## 1. System context

```mermaid
flowchart LR
  user([Data engineer / analyst])
  sched([OS scheduler / Airflow / GitHub Actions])
  subgraph DUE["DUE (single Python package)"]
    cli[CLI: due …]
    ui[Local UI: due ui]
    api[Python API: due.run]
    engine[[Engine]]
  end
  apis[(Any API<br/>REST · GraphQL · SOAP · files · reports)]
  lake[(Data lake<br/>local · S3 · GCS · ADLS)]
  secrets[(Secrets<br/>env · keyring · AWS/GCP/Azure)]
  alerts([Slack · Teams · Email · GChat · Discord · PagerDuty · Webhook])
  otel([OTel / OpenLineage backends])
  down([Downstream: Spark · DuckDB · BigQuery · dbt …])

  user --> cli & ui
  sched --> cli
  cli & ui & api --> engine
  engine -- HTTP(S) --> apis
  engine -- data + _due metadata --> lake
  engine --> secrets
  engine --> alerts
  engine -. optional .-> otel
  lake --> down
```

DUE has **no server, database or daemon**. Everything it needs to resume lives in the lake (ADR-006). The UI is a local process that edits the same YAML the CLI runs (ADR-008).

---

## 2. Component view

```mermaid
flowchart TB
  subgraph Interfaces
    CLI[cli] --- UI[ui] --- PYAPI[api]
  end
  subgraph Config
    LOADER[spec.loader] --> TEMPL[spec.templating]
    LOADER --> SECRETS[spec.secrets]
    LOADER --> MODELS[spec.models]
  end
  subgraph Execution
    PLANNER[run.planner] --> RUNNER[run.runner]
    RUNNER --> UNIT[run.unit<br/>one per stream×partition×window]
    RUNNER --> LOCK[state.lock]
  end
  subgraph "Extraction pipeline (per unit)"
    SRC[sources.*<br/>rest · graphql · soap · file · report · child] --> HTTP[http.client<br/>auth · chain · ratelimit · retry · circuit · limits]
    SRC --> PAG[paginate.*]
    HTTP --> DEC[decode.*]
    DEC --> SEL[process.selector]
    SEL --> KEYS[integrity.required<br/>key + cursor present]
    KEYS --> CDC[process.cdc window filter]
    CDC --> META[process.metadata]
    META --> PII[integrity.pii]
    PII --> DEDUP[process.dedup]
    DEDUP --> WR[sink.writer → formats]
    KEYS -- missing key/cursor --> REJ[sink.rejected]
    DEC -- unparseable --> REJ
  end
  subgraph Lake
    COMMIT[sink.commit] --> LAKEFS[sink.lakefs on fsspec]
    STATE[state.store] --> LAKEFS
    MAN[sink.manifest] --> LAKEFS
  end
  subgraph Post-run
    INT[integrity.checks<br/>reconcile · min_records · volume_collapse · rejected ratio]
    DEL[process.deletes snapshot diff]
    EVT[observe.events] --> RULES[alert.rules + throttle] --> CH[alert.channels.*]
    EVT --> REPORT[observe.report HTML]
    EVT --> OTEL[observe.metrics / lineage]
  end

  Interfaces --> Config --> Execution
  UNIT --> SRC
  WR --> COMMIT
  UNIT --> INT & DEL
  COMMIT --> STATE
  RUNNER --> EVT
```

| Component | Responsibility | Key ADR |
|---|---|---|
| `spec` | Load the project and sources, merge profiles, resolve `${secrets}`, validate (pydantic) | 001 |
| `run.planner` | Expand streams × matrix partitions × windows into `WorkUnit`s, frozen into a `RunPlan` | 002 |
| `run.runner` | Acquire locks, schedule units under concurrency limits, collect results, emit events | 004, 006 |
| `sources` | Turn a stream spec into a sequence of requests, including multi-step flows (chain, report-poll, child fan-out) | 001 |
| `http` | Single async client: auth, rate limiting, retry, circuit breaker, ETag, proxy/CA/mTLS, safety limits | 004 |
| `paginate` | Seven strategies that compute the next request from the last response | — |
| `decode` | Bytes → records: JSON, NDJSON, XML/SOAP, CSV/TSV, Excel, Parquet, text, archives | 003 |
| `process` | Selector, reading hooks (auth, paginate, parse), metadata columns, dedup, CDC filter, delete detection. **No transforms (EL only)** | 002, 007 |
| `integrity` | Extraction completeness (pagination integrity, required key and cursor, reconcile, min_records, volume_collapse, rejected ratio) and PII protection. **No business DQ or schema drift** | — |
| `sink` | Batch writer, formats, staging, commit, publish, manifest, rejected | 002, 003, 005 |
| `state` | Per-partition state files, pointers, key index, lease lock | 006 |
| `alert` | Rules, throttle and dedup, 7 channels | — |
| `observe` | Events, structured logs, HTML report, OTel, OpenLineage | — |
| `schedule` | OS registration and template export | 010 |
| `ui` | Local Starlette app: spec builder, preview, runs | 008 |

---

## 3. Data flow through one work unit

```
request ─► response bytes ─► decode ─┬─► select ─► record (exactly as the API returned it)
                                     └─► unparseable ─► _rejected/
  ─► key + cursor present? ── no ─► _rejected/ (reason recorded)
  ─► CDC window filter (drop out-of-window) ─► add _due_* metadata ─► PII (hash/mask/drop) ─► _due_hash
  ─► dedup (attempt map + lookback index of earlier windows) ─► writer (staging parts)
after the unit: integrity checks (reconcile · min_records · volume_collapse · rejected ratio) ─► commit or block
```

**Ordering rules:**
- **DUE is EL, not ETL.** Records are not transformed. Apart from PII protection (when configured) and the added `_due_*` columns, the landed record is byte-for-byte what the API returned, re-encoded only into the chosen file format.
- The CDC filter runs before metadata, so out-of-window records are never counted or rejected. It runs client-side even when the API filters server-side, which keeps windows exact (ADR-002).
- PII runs before anything is written, `_rejected/` included.
- `_due_hash` is computed on the payload **after** PII, so the hash never leaks raw values.
- Dedup is streaming-safe. An exact duplicate is skipped. A changed version of a key already written in the same attempt is written again as `update`, and the `latest` view resolves it by `_due_cursor`.

---

## 4. Run lifecycle

```mermaid
sequenceDiagram
  autonumber
  actor U as User / Scheduler
  participant C as CLI / API / UI
  participant P as Planner
  participant R as Runner
  participant L as Lake (_due)
  participant W as WorkUnit
  participant A as API
  participant N as Alerts/Report

  U->>C: due run [streams] --profile prod
  C->>C: load + validate spec, resolve secrets
  C->>P: plan(project, selection)
  P->>L: read state/<partition>.json for each selected partition
  P-->>R: RunPlan (units with frozen windows), saved to _due/runs/<run_id>.json
  loop each stream (bounded concurrency)
    R->>L: acquire lease lock.json (wait | skip)
    R->>L: recover: pointer ahead of state? roll state forward
    par units of this stream
      R->>W: execute(unit)
      W->>A: requests (paginate / fan-out / poll)
      A-->>W: responses
      W->>L: write parts to _due/staging/<attempt>/
      W->>L: commit (ADR-002), then advance state
      W-->>R: UnitResult(stats, integrity, observed fields)
    end
    R->>R: collect integrity results and delete detection
    R->>L: release lock
  end
  R->>L: write run summary
  R->>N: events → alert rules → channels, HTML report, OTel
  R-->>C: RunResult (exit code 0 / 1 / 2)
```

**Exit codes:**
- `0`: success, or skipped because of a lock.
- `1`: at least one unit failed, or an integrity check set to `fail` blocked a commit.
- `2`: config or validation error, nothing ran.
- `3`: a safety limit was exceeded.

---

## 5. Commit protocol (G1–G3)

```mermaid
sequenceDiagram
  autonumber
  participant W as WorkUnit
  participant S as _due/staging/<att>
  participant D as data/…/win=<w>/
  participant T as _due/trash
  participant P as _due/current/<w>.json
  participant M as _due/manifests
  participant ST as _due/state/<p>.json

  W->>S: write part-00000…N (checksums)
  W->>M: manifest(att, status=staged, files, counts, window)
  alt window already has a current attempt (rerun)
    W->>T: move old att parts out of data/ (gap_first)
  end
  W->>D: publish parts → att=<att>/ (rename or server-side copy)
  W->>P: put_if_match(pointer → att)
  W->>M: att committed; old att superseded
  W->>ST: put_if_match(state: watermark, generation+1)
  Note over W,ST: A crash before the pointer write leaves the old view intact, and the attempt becomes an orphan (GC).<br/>A crash after the pointer but before state is fixed by roll-forward on the next run.
```

---

## 6. Failure and resume (G6)

```mermaid
sequenceDiagram
  autonumber
  participant W as WorkUnit
  participant A as API
  participant S as staging
  participant CP as checkpoint (in staging manifest)

  loop pages
    W->>A: GET page k (retry: request layer)
    A-->>W: 200
    W->>S: append to part buffer
    alt part rolled over
      W->>S: flush part-j + checksum
      W->>CP: checkpoint {part j, pagination cursor after page k}
    end
  end
  Note over W: process killed during page k+3
  W->>CP: (next run) same window, resume attempt?
  CP-->>W: last verified part j, cursor
  W->>S: discard unverified parts after j
  W->>A: continue from cursor (page layer)
```

**Resume conditions:**
- the same window is being re-run (`due retry`, or the next `due run` of an uncommitted window),
- the spec hash hasn't changed, and
- the paginator is resumable (cursor, next URL, link header, page number, offset).

Otherwise DUE starts a fresh attempt. G2 still holds, because the commit replaces.

**Retry layers:**
1. **Request:** jittered backoff, honoring `Retry-After`.
2. **Page:** resume from checkpoint.
3. **Stream:** `retry.stream_attempts`.
4. **Run:** `due retry <run_id>` re-runs only failed units with their frozen windows.

**Poison page:** after the retries are exhausted, `on_poison_page: fail | skip` applies. `skip` writes the raw response into `_rejected/` and emits a `page.poisoned` event, which raises an alert.

---

## 7. Multi-step sources

### 7.1 Request → poll → download (report APIs)
```mermaid
sequenceDiagram
  participant W as WorkUnit
  participant A as API
  W->>A: POST /reports {window}  (step: create)
  A-->>W: {id: 42}
  loop until condition or poll.timeout
    W->>A: GET /reports/42  (step: poll, backoff)
    A-->>W: {status: RUNNING}
  end
  A-->>W: {status: DONE, url: …}
  W->>A: GET {{ steps.poll.url }}  (step: download, streamed to temp file)
  W->>W: decode (csv.gz / json / parquet …) → pipeline
```

### 7.2 Auth chain (log in → token → calls)
The token from `steps.login` is cached in memory for `ttl`. On a `401` it is refreshed **once**, then the original request is retried. Tokens are treated as secrets and redacted in logs.

### 7.3 Child / fan-out
The parent's unit runs first, and the child consumes the records the parent committed in the same run (a failed parent means a skipped child). If the parent isn't selected, the child reads the parent's `latest` view. For each parent record, `{{ parent.id }}` builds a child request. Children run under `child.max_concurrency`. A child stream can be landed as its own dataset or embedded into the parent (`child.mode: separate | embed`).

---

## 8. Lake layout

```
<root>/
  _due/runs/<run_id>.json                       # run summary (plan + results)
  _due/alerts/throttle.json                     # alert dedup/throttle state
  <source>/<stream>/
    data/dt=2026-11-27/[p=<partition>/]win=<window_id>/att=<attempt_id>/part-00000.parquet
    _rejected/dt=2026-11-27/att=<attempt_id>/part-00000.ndjson
    _due/
      state/<partition>.json            # one per partition: watermark, generation, window seqs
      current/<partition>/<window_id>.json
      manifests/<attempt_id>.json
      staging/<attempt_id>/…            # never read by consumers
      trash/<attempt_id>/…              # superseded parts, removed by prune
      keys/<partition>/recent.ndjson.gz          # lookback key→hash index, tagged by window seq (G4)
      keys/<partition>/snapshot-<seq>.ndjson.gz  # delete detection key sets
      lock.json
```

---

## 9. UI save flow (ADR-008)

```mermaid
sequenceDiagram
  actor U as User (browser, localhost)
  participant UI as due ui (Starlette)
  participant E as Engine
  participant F as Spec file (YAML)
  U->>UI: edit form (auth, pagination, integrity, PII…)
  UI->>E: validate(model)
  E-->>UI: errors / ok
  U->>UI: Preview
  UI->>E: preview(stream, limit=50)  (same code as `due preview`)
  E-->>UI: records + detected fields (key/cursor/PII suggestions) + doctor hints
  U->>UI: Save
  UI->>F: ruamel round-trip write (comments preserved), secrets → ${ENV}/keyring
```

---

## 10. Deployment views

| Where | How |
|---|---|
| Laptop (Windows/macOS/Linux) | `pipx install "due-extractor[ui,parquet]"`, then `due init` → `due run` → `due schedule add` |
| VM / on-prem server | Same, with cron or Task Scheduler, plus proxy/CA settings in the profile |
| Container | `ghcr.io/<org>/due:<ver>` (`[all]` extras). `due run --profile prod` as the entrypoint. Works on Cloud Run Jobs, ECS/Fargate, Azure Container Apps Jobs and Kubernetes CronJobs |
| CI / GitHub Actions | `due schedule export --to github-actions` |
| Orchestrators | `from due import run` inside an Airflow/Dagster/Prefect task. Ready-made operators come in v2 |

---

## 11. Cross-cutting concerns

| Concern | Design |
|---|---|
| **Security** | `${}` secrets are resolved once and wrapped in `Secret` objects that redact themselves. Logs, the report and alerts go through a redaction filter. Hooks load only from the project. The UI is localhost-only with a session token. XML is parsed through defusedxml. TLS is verified by default; `verify: false` needs an explicit spec flag and logs a warning. |
| **Privacy** | No telemetry. PII protection is applied before anything is written. |
| **Observability** | JSON logs (`run_id`, `stream`, `partition`, `attempt_id`, `event`), a Rich console view for people, the HTML report, and optional OTel metrics and OpenLineage events. |
| **Performance** | Async I/O, streaming, bounded part files, CPU work in threads, HTTP/2 when the server offers it (httpx `[http2]`), connection pooling per host. |
| **Portability** | `pathlib`/fsspec URLs only, no absolute paths, Python 3.12+, CI on Windows, macOS and Linux. |
| **Extensibility** | Hooks (project) → plugins (entry points, after v1). New paginators, decoders, channels and sinks are registered behind protocols. |
| **Branding** | "DUE · by Abhishek Manjunatha" on the CLI version and banner, UI header and footer, report footer, and alerts (can be switched off) — see plan §1. |

---

## 12. Traceability (FR → components)

| FR | Components |
|---|---|
| 4.1 Sources | `sources.*`, `http.*`, `paginate.*`, `process.selector` |
| 4.2 Formats | `decode.*`, `sink.formats.*` |
| 4.3 Reliability | `http.retry`, `http.circuit`, `http.ratelimit`, `http.limits`, `sink.rejected`, `run.unit` checkpoint |
| 4.4 CDC & dedup | `run.planner` (windows), `process.cdc`, `process.dedup`, `process.deletes`, `process.metadata` |
| 4.5 Integrity / PII | `integrity.checks`, `integrity.pii`, `paginate` loop guard, `sink.rejected` |
| 4.6 Destinations | `sink.lakefs`, `state.lock`, `sink.commit`, `cli.prune` |
| 4.7 Alerting | `observe.events`, `alert.*`, `observe.report`, `observe.metrics`, `observe.lineage` |
| 4.8 UX | `cli.*`, `ui` |
| 4.9 Scheduling | `schedule.*` |
| 4.10 Packaging | `pyproject` extras, `api` |
| 4.11 Rerun safety | `sink.commit`, `state.store`, `state.lock`, `process.dedup`, `run.unit`, `cli.retry` |

---

## 13. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Scope is large for v1 | Staged releases 0.1 → 1.0, with each stage usable on its own |
| Object-store rename isn't atomic | Staging + pointer protocol, `gap_first` ordering, documented reader guidance (ADR-002) |
| APIs reorder data during offset pagination | `due doctor` detects it and recommends cursor or time-window pagination |
| Hook code can do anything | Project-local only, documented as trusted code, never fetched remotely |
| Public test APIs change or go down | Contract tests replay cassettes, live tests are nightly and non-blocking, the matrix has redundancy for each pattern |
| UI scope creep | The UI only calls engine functions. Any feature missing from the CLI is out of scope for the UI |
