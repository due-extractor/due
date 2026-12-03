# Limitations

What DUE deliberately doesn't do, and what it doesn't do yet.

## By design

- **No transformation.** DUE is EL only: records land as the API returned them, plus `_due_*` metadata and PII protection. Flattening, typing, joining and business rules belong downstream (dbt, Spark, your warehouse). There are no transform hooks.
- **No data-quality rules.** The integrity checks ask only whether DUE got everything the API had. Rules about the data itself belong downstream too.
- **No scheduler or server.** DUE runs when something calls `due run`: cron, Task Scheduler, Airflow, GitHub Actions or a cloud scheduler. `due ui` is a local tool for one person, bound to `127.0.0.1`.
- **No database destinations.** DUE writes files (NDJSON, CSV, Parquet, Avro) to a folder or object store. Loading them into a warehouse is the warehouse's job, for example an external table over the lake.
- **No schema registry.** The manifest lists the fields and types seen in each load, for your tools to use; DUE doesn't version schemas or alert on drift.

## Current limits

- **One machine at a time.** The shared API rate limit coordinates DUE processes on one machine. Processes on different machines (pods, workers on several hosts) each have their own; give them an orchestrator pool per API, or split the rate between them.
- **One core per process.** A DUE process uses about one CPU core (Python's GIL). It runs tables concurrently for I/O, but for more CPU, run more processes: the Airflow export does this per table.
- **Large single responses.** A JSON response is parsed whole. DUE refuses one that wouldn't fit in the memory budget, with the options, but it can't stream-parse a single huge JSON document. Paged APIs and file downloads (NDJSON, CSV, Parquet) are streamed.
- **Memory budget on macOS** is advisory, because macOS doesn't report current memory use. Peaks are still recorded.
- **Poison-page skipping** only works with `none`, `page_number`, `offset_limit` and `time_window` paging. Cursor, next-URL, Link-header and hook paging take the next request from the page itself.
- **Resuming a half-loaded window** works for REST, GraphQL, SOAP and file streams. Child streams and `time_window` paging start the window again.
- **Cloud storage** goes through fsspec (S3, GCS, Azure). Azure Data Lake Gen2 was tested end to end on a real account for 1.0, and GCS on a real bucket in 0.3. S3 is covered by unit tests and shares their code path; a test against real S3 is still to come.
- **No stable Python API.** Use the CLI, or call it from Python with `subprocess`. Its exit codes, the run summary JSON and the lake layout are the stable interface.
- **The UI wizard** sets up no auth, API key, bearer and basic auth only. Use YAML for OAuth2, login chains and hooks.

## Compatibility

The spec format is frozen at `spec_version: 1` for 1.x: changes within 1.x only add optional settings. A breaking change would need `spec_version: 2`, a new major version and an automatic `due migrate` step. `due migrate --check` in CI tells you when a file needs upgrading.
