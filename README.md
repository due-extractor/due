# DUE
<sub>by Abhishek Manjunatha</sub>

**Declarative Universal Extractor.** Extract from any API and land it in your data lake, with no custom scripts. DUE handles REST, GraphQL, XML/SOAP, files and report APIs, plus auth, pagination, rate limits, retries, safe incremental loads and deduplication. Records land unchanged in local storage, S3, GCS or ADLS. It is EL only: transformation belongs downstream.

> **Status: 0.9 is on PyPI (`due-extractor`), and 1.0 is in progress.** M1–M8 are released. M9 (resource-aware execution) and the 1.0 hardening are on `main`. Spec v1 is final. Still to do for 1.0: the release itself (Azure Data Lake is now tested end to end; the real S3 test waits for an AWS account). The plan and SDLC roadmap are in [docs/DUE_PLAN.md](docs/DUE_PLAN.md).

## Documentation
The user guide lives in [docs/guide/](docs/guide/) and is published with each release at **https://due-extractor.github.io/due/**. Build or preview it locally:
```powershell
uv run --group docs mkdocs serve      # http://127.0.0.1:8000
uv run --group docs mkdocs build --strict
```

## Design (Phase 2 approved · spec v1 frozen)
- [High-level design](docs/design/HLD.md) · [Low-level design](docs/design/LLD.md) · [Spec v1 reference](docs/design/SPEC_V1.md)
- [UI wireframes](docs/design/UI_WIREFRAMES.md) · [Architecture decisions](docs/adr/README.md)
- [Sample connectors on real public APIs](connectors/)
- [Design review log and reviewer checklist](docs/design/REVIEW_LOG.md)

## What works today
- `due validate`: checks a project (every profile) or a single source file against spec v1: unknown keys with "did you mean", file and line, secrets syntax, templates, hooks, and stream references.
- `due config show [source[.stream]]`: every effective setting and the layer it came from (defaults, project, profile, source, stream, env).
- `due spec fields [path] [-m]`: every spec field tagged `*` mandatory, `* when …` conditional, or optional (with its default), plus type, rules and description. The same catalog generates the [field reference](docs/design/SPEC_V1_FIELDS.md) and `due spec schema` (JSON Schema for editor autocomplete).
- `params:`: declare each `${NAME}` placeholder (required/optional, type, pattern, allowed values, min/max, secret). `due validate --check-secrets` checks the real values without printing secrets.
- `due migrate [--check]`: upgrades spec files to the current `spec_version`, keeping comments. Today every v1 file is current. Release notes are in [CHANGELOG.md](CHANGELOG.md).
- `due --version`
- All defaults live in [`src/due/defaults.yaml`](src/due/defaults.yaml) (ADR-011). Override project settings with `DUE__SECTION__KEY=value`.

**M2 (HTTP core) is built.** It's a resilient async client: every auth type (API key, bearer, basic, OAuth2 client credentials, login chains, Python hooks), token-bucket and adaptive rate limiting (Retry-After, X-RateLimit-*, body backoff), retries with jittered backoff, a circuit breaker, another whole attempt for a stream that keeps failing (resuming from its last checkpoint, `retry.stream_attempts`), safety limits, ETag/Last-Modified requests, corporate CA bundles, mTLS, proxies and optional HTTP/2. Secrets are redacted from every error.

**M3 (sources, pagination and decoders) is built.**
- **Stream types:** REST, GraphQL, SOAP, file downloads (streamed to disk), request → poll → download reports, and child streams.
- **Pagination:** all 7 styles, each guarded against loops.
- **Decoders:** JSON, NDJSON, CSV/TSV, XML (XPath, entity-attack protection), Excel, Parquet, text and zip/gzip archives.
- **Also:** matrix partitions and incremental windows.
- **`due preview source.stream`** fetches real records without writing anything.

17 example connectors on real public APIs are in [connectors/](connectors/).

**Release 0.1 is feature-complete:** `due run` extracts streams into a local lake (`file://`, NDJSON, gzip).
- **Commit protocol:** a failed run leaves nothing readable, a rerun replaces its window, and state never runs ahead of the data.
- **Duplicate check across overlapping windows.**
- **Lease locks,** plus `due unlock` for crashed runs.
- **`_rejected/`** for records without a key or cursor.
- **Explicit PII field actions** (hash, mask, drop).
- **A `_due_*` metadata column on every record.**

**Release 0.3 (M4) is feature-complete.**
- **Cloud lakes:** `s3://`, `gs://` and `abfs://` through fsspec (install `due-extractor[s3]`, `due-extractor[gcs]` or `due-extractor[azure]`).
- **Output formats:** NDJSON, CSV, Parquet and Avro, compressed with gzip, zstd or snappy.
- **Delete detection:** `deletes: { mode: snapshot_diff, every: 7d }` lands tombstones (`_due_op: delete`) for keys that disappeared.
- **Resume (G6):** a long extraction that dies continues from its last page checkpoint.
- **`matrix_from`:** partitions fed from another stream's records.
- **`due backfill src.stream --from … --to …`:** replaces those windows and never moves the watermark back.
- **Housekeeping:** `due retry RUN_ID` re-runs only failed units with their original windows; `due state show|reset`; `due prune` applies `retention`.
- **Crash suite:** tests kill a run at every commit step and check that no data is lost or duplicated and state never runs ahead (G1–G7).

**M5 (integrity and PII) is built**, and goes out in 0.5 together with M6:
- **Integrity checks:**
  - `reconcile_total` compares the fetched count with the API's own total, and is on automatically when the paginator reads one.
  - `min_records` catches a silent `200 []`.
  - `volume_collapse` warns when the count drops far below recent runs.
  - `max_rejected_ratio` limits keyless or unparseable records.
  - `fail` blocks the commit and keeps the previous data. `warn` commits and reports it.
- **PII detection** of emails, phone numbers, card numbers, tokens and IP addresses, before anything is written. A detected field gets `pii.default_action` and a `pii.detected` notice, so you can add an explicit `pii.fields` rule.

**M6 (alerting and observability) is built**, and released in **0.5** (`pipx install due-extractor`):
- **Alerts** to Slack, Microsoft Teams, Google Chat, Discord, PagerDuty, email (SMTP) or any webhook.
  - Rules decide which events go where.
  - `throttle` stops a flapping API from flooding a channel.
  - Each channel gets one grouped message per run.
- **Every run gets a self-contained HTML report** next to its summary. `due runs` lists history and `due report RUN_ID --open` opens one.
- **`observe.log_format: json`** prints one JSON event per line for log shippers.
- **OpenLineage** run events and **OpenTelemetry** metrics (the `otel` extra), both optional.

**M7 (developer tools) is built**, and released in **0.7** (`pipx install due-extractor`):
- **`due init --from-url | --from-curl | --from-har | --from-postman | --from-openapi`** drafts a source file. It suggests records, pagination, key, cursor and PII rules. Credentials become `${NAME}` placeholders.
- **`due doctor`** checks a stream against the live API: auth, pagination ends, page overlap, sort stability and rate headroom. **`due discover`** lists fields and suggests key, cursor and PII rules.
- **`due plan`** shows what a run will do and roughly how many requests it will take.
- **`due test record` / `due test replay`** records real responses once (secrets redacted, PII protected) and replays them offline in CI with assertions.
- **`due query "SQL"`** runs DuckDB over the lake's current data (`<source>__<stream>` and `…__latest` views). **`due diff RUN_A RUN_B`** compares two runs row by row.
- **`due schedule add|list|remove`** registers runs with cron or Windows Task Scheduler. **`due schedule export --to github-actions|airflow|cloud-scheduler|eventbridge`** writes a template.

**M8 (local UI) is built**, and released in **0.9** (`pipx install "due-extractor[ui]"`):
- **`due ui`** (`pip install "due-extractor[ui]"`) opens a local web UI on `127.0.0.1` only, signed in with a one-time token from the terminal.
- **New-source wizard:** paste a URL or curl command (or import OpenAPI, Postman or HAR). Then set auth, paging, records, keys, incremental loading, PII and integrity checks by clicking, with a live preview and doctor at each step. It saves plain YAML, and secrets go to the OS keyring or `.env`, never into the YAML.
- **Other screens:** a source editor, run now with live progress, run history and reports with Retry failed, schedules, and settings (destination, PII defaults, test alerts). Settings edits keep your comments.

**Memory adapts to where DUE runs** (1.0, ADR-012):
- **Budget:** each `due run` has a memory budget: the container's limit when there is one, otherwise 512 MB. Change it with `engine.memory: 1GB` (or `DUE__ENGINE__MEMORY=1GB` for one Airflow task).
- **What it controls:** DUE sizes its buffers from the budget, spills to disk under pressure, and stops cleanly, resumable, before going over. It never just gets killed.
- **Cost per table:** every table's peak memory, CPU time and requests are recorded in each run (`due runs`, the HTML report, OpenTelemetry), so you can size workers from real numbers.
- **Parallel tables:** tables in one run load in parallel as far as memory and CPU allow (`run.max_concurrency` is the upper limit).
- **Shared API limits:** parallel `due run`s on one machine (for example Airflow tasks) share each API's `requests_per_second` instead of each using all of it, so they don't trigger 429s.
- **Airflow, sized by evidence:** `due schedule export all --to airflow --cron "0 2 * * *"` writes a DAG with one task per table. Each task takes the pool slots its table measured, with a matching memory budget, and the DAG keeps those slots current after every run. `due plan --json` shows the same numbers for any orchestrator.

## Install
```powershell
pipx install "due-extractor[parquet]"     # or: uv tool install due-extractor
due --version
```
The PyPI package is `due-extractor`; the command and the Python import are both `due`.

Or with Docker (from 1.0), the project mounted at `/project`:
```console
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/project" ghcr.io/due-extractor/due run
```

## Try it
```powershell
uv sync --group dev
uv run due validate connectors
uv run due config show usgs.earthquakes -C connectors -p cloud
uv run due spec fields source.auth --mandatory
uv run due preview wikipedia.recent_changes -C connectors -n 10
uv run due preview github.issues -C connectors --partition repo=pandas-dev/pandas
uv run due run ecb usgs -C connectors          # lands in connectors/lake/ (git-ignored)
uv run due run usgs -C connectors              # re-run: only the lookback overlap, unchanged records skipped
uv run due backfill github.issues --from 2026-11-01 --to 2026-11-08 -C connectors
uv run due state show usgs.earthquakes -C connectors
uv run due prune --dry-run -C connectors
uv run due runs -C connectors
uv run due init my-project --from-url "https://dummyjson.com/users?limit=30&skip=0"
uv run due doctor dummyjson.users -C my-project
uv run due query "SELECT count(*) FROM dummyjson__users__latest" -C my-project
uv run due ui -C my-project      # needs the [ui] extra (included in the dev group)
uv run due report <run_id> --open -C connectors
```

## Develop
```powershell
uv run ruff format src tests tools; uv run ruff check src tests tools
uv run mypy src tools
uv run python tools/check_hardcoding.py
uv run pytest --cov            # unit + contract + e2e tiers (offline)
uv run pytest -m live          # real public APIs and httpbin chaos tests; nightly in CI
uv run pytest -m perf          # 1M records within a given memory budget, 256 MB and 1 GB (minutes per case); nightly in CI
uvx bandit@1.9.4 -c pyproject.toml -r src   # static security scan (also a CI job, with pip-audit)
uv build --wheel -o dist; uv run python tools/first_run.py --wheel (Get-Item dist/*.whl)   # new-user path, timed (NFR5)
```
CI runs the same gates on Windows, macOS and Linux with Python 3.12 and 3.14 ([ci.yml](.github/workflows/ci.yml)).

**Test tiers:**
- **unit** (`tests/unit/`): no network.
- **contract** (`tests/contract/`): every example connector replayed offline from recorded real responses in `connectors/tests/cassettes/` (secrets redacted, PII hashed). When an API changes, re-record with `uv run due test record <source.stream> -C connectors --pages 2`.
- **e2e** (`tests/e2e/`): the real `due` executable driving `init` → `validate` → `run` → `query` → `diff` → `retry` against a local HTTP API.
- **live** (`tests/live/`): real public APIs.
- **perf** (`tests/perf/`): memory and throughput budgets.

## Layout
- `src/due/`: the package (`spec/`, `secrets/`, `http/`, `paginate/`, `sources/`, `decode/`, `lake/` storage and writers, `run/` planner, runner and prune, `cli/`)
- `connectors/`: example project on real public APIs (also the validation fixture)
- `tests/`: unit, contract, e2e, live and perf tiers
- `tools/`: repo tooling (the hard-coding lint)
- `docs/`: plan, design and ADRs
- `legacy/`: the old bk-pipeline code and its history, kept locally for reference only and **git-ignored**
