# Changelog

All notable changes to DUE (`due-extractor` on PyPI). The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/) from 1.0.

**Spec compatibility:** every release so far reads `spec_version: 1`. All spec changes since the
v1 design freeze (2026-11-27) were additive, so no existing project needs changes. From 1.0,
breaking spec changes only come with a new major version and a `due migrate` step.

## [Unreleased] — 1.0.0

### Added
- **Resource-aware execution (M9, ADR-012):**
  - **Memory budget per run** (`engine.memory`): the container limit when there is one, otherwise 512 MB, or a size you set. DUE derives its buffer sizes from it, moves data to disk early under pressure, and stops cleanly (resumable) before going over. `due run` prints the peak against the budget.
  - **Cost per table:** each table's peak memory, CPU time, wall time, requests and 429s are recorded in the run summary, `due runs`, the HTML report and OpenTelemetry metrics.
  - **Parallel tables inside one run** (`run.max_concurrency`, declared earlier but never built until now). Tables are admitted only while measured memory and CPU allow.
  - **One API rate limit shared by every DUE process on a machine** (`rate_limit.scope: machine`, the default).
  - **`due plan --json`** gives the slots each table needs from a pool of 100, from its measured cost. **`due schedule export --to airflow`** writes a DAG with one task per table, sized pool slots, a matching memory budget, and a task that refreshes the slots after every run.
- **Retry layers completed:**
  - **Stream attempts** (`retry.stream_attempts`, default 2): a table that fails transiently is tried again as a whole, continuing from its last saved page.
  - **Page retry:** a page that fails to decode is fetched again (3 tries in all).
  - **Poison pages** (`retry.on_poison_page: fail | skip`): with `skip`, a page that keeps failing goes to `_rejected/` with its raw body, a `page.poisoned` alert fires, and the run carries on. This works with page-number, offset and time-window paging; `due validate` rejects it for others.
- **`engine.keyindex_max_rows` warning:** an oversized lookback index produces a run warning with the size and the current lookback.
- **`due migrate`** (with `--check` for CI): upgrades spec files to the current `spec_version`, keeping comments. Today every v1 file is already current.
- **Documentation site** (MkDocs): a user guide, the spec, field and CLI references, the design decisions and this changelog. Published to GitHub Pages with each release.
- **Docker image** `ghcr.io/due-extractor/due` (linux/amd64 and linux/arm64) with the cloud-ready extras, running as a non-root user, published with each release with a provenance attestation and an SBOM.
- **A first-run check** on Linux, Windows and macOS (install to first extraction, timed) gates every release.
- **UniProt example connector:** a real asynchronous job API (create → poll → download), now part of the contract tests.
- **Test tiers:** contract tests replaying recorded responses from every example connector, end-to-end tests of the real `due` executable, perf tests (1M records within a given memory budget, nightly), and a security scan (bandit, pip-audit) in CI.

### Changed
- **Default `rate_limit.burst` is now half the rate** when not set (it was equal to the rate). A burst as large as the API's own bucket left no margin and produced occasional 429s. An explicit `burst` is used as given.
- **A failing table is now tried twice** by default (`retry.stream_attempts: 2` now takes effect). Set it to 1 for the old fail-at-once behaviour.
- **Memory defaults lowered** from measurement: `dedup_memory_records` and `keyindex_memory_rows` 500k → 200k, `parquet_row_group_bytes` 64 MB → 16 MB. With `engine.memory`, these now default to `auto` (derived from the budget).
- **A `Retry-After` longer than `retry_after_max` (15m) fails at once** with the wait and the time to run again, instead of retrying for hours.
- A single huge JSON response is checked against the memory budget before parsing.

### Fixed
- `due query "SELECT * …"` crashed on timestamp columns (missing `pytz`).
- Peak memory for large Parquet loads on x86 Linux, through streaming Parquet/Avro writes and Arrow's system allocator.
- A report poll condition that named a field missing from the response (for example once a status call redirects to the results) crashed with a template error, or with `is not none` counted as ready too early. In conditions, a missing field is now undefined: false, unequal to anything, and testable with `is defined`. A condition that still cannot be evaluated fails with a clear error naming it.
- `due test record` crashed on a GET that redirected (the redirect's body had not been read).
- **Stream lock on GCS and Azure** (found on real ADLS Gen2): taking the lock checked for the lock file and then wrote it, so runs on different machines could both take it (8 of 8 racing processes did). The lock and manifests are now a single conditional write on every object store, as they already were on S3.
- **Azure Data Lake Gen2 lakes** (hierarchical namespace): folders emptied by a commit or prune stayed behind. Each later run reported every old staging folder as an "unfinished attempt", and could roll back a superseded attempt and delete its manifest. Emptied folders are now removed, and recovery leaves superseded attempts alone.
- Validation messages containing square brackets lost them in the terminal (a name pattern showed as `'^{0,62}$'`). A bad name is now explained: use lowercase letters, digits and underscores, starting with a letter.

## [0.9.0] — 2026-11-28
### Added
- **`due ui`** (extra `ui`): a local web UI on `127.0.0.1` with a one-time sign-in token. A new-source wizard (paste a URL or curl command, or import OpenAPI, Postman or HAR) with a live preview and doctor at each step, a source editor, run now with live progress, run history and reports, schedules, and settings. It saves plain YAML, and secrets go to the OS keyring or `.env`.

## [0.7.0] — 2026-11-28
### Added
- **Developer tools:** `due init --from-url | --from-curl | --from-har | --from-postman | --from-openapi`, `due doctor`, `due discover`, `due plan`, `due test record | replay`, `due query` (DuckDB over the lake), `due diff`, and `due schedule add | list | remove | export` (cron, Windows Task Scheduler; templates for GitHub Actions, Airflow, Cloud Scheduler and EventBridge).

## [0.5.0] — 2026-11-28
### Added
- **Integrity checks:** `reconcile_total`, `min_records`, `volume_collapse` and `max_rejected_ratio`, each able to block the commit or warn.
- **PII detection** (emails, phone numbers, card numbers, tokens, IP addresses) before anything is written.
- **Alerts** to Slack, Microsoft Teams, Google Chat, Discord, PagerDuty, email or any webhook, with rules and throttling. An HTML report for every run, `due runs`, `due report`, JSON logs, OpenLineage and OpenTelemetry.

## [0.3.1] — 2026-11-28
First release on PyPI (`v0.3.0` was tagged but never published).
### Added
- **Spec v1:** YAML projects and sources, profiles, `${NAME}` placeholders with `params`, `due validate`, `due config show`, `due spec fields | schema`.
- **HTTP core:** every auth type (API key, bearer, basic, OAuth2 client credentials, login chains, hooks), token-bucket and adaptive rate limiting, retries with backoff, a circuit breaker, safety limits, conditional requests, corporate CA bundles, mTLS, proxies and HTTP/2.
- **Sources:** REST, GraphQL, SOAP, files, report APIs and child streams; 7 pagination styles; JSON, NDJSON, CSV, XML, Excel, Parquet, text and archive decoders; matrix partitions and incremental windows; `due preview`.
- **Lake:** local, S3, GCS and ADLS; NDJSON, CSV, Parquet and Avro; a commit protocol with rerun guarantees G1–G7, deduplication, lease locks, delete detection, resume from checkpoints, `due backfill`, `due retry`, `due state` and `due prune`.

[Unreleased]: https://github.com/due-extractor/due/compare/v0.9.0...HEAD
[0.9.0]: https://github.com/due-extractor/due/compare/v0.7.0...v0.9.0
[0.7.0]: https://github.com/due-extractor/due/compare/v0.5.0...v0.7.0
[0.5.0]: https://github.com/due-extractor/due/compare/v0.3.1...v0.5.0
[0.3.1]: https://github.com/due-extractor/due/releases/tag/v0.3.1
