# ADR-007: Immutable raw zone

**Status:** Accepted · 2026-11-27 · Supersedes the legacy rollup merge

## Context
The legacy extractor re-read, merged and re-uploaded one `data.ndjson` per day on every run. That costs a full read and a full write every time, and a failure in the middle risks the whole day's data.

## Decision
- **Committed files are never modified.** Every attempt writes new files under its own `att=<attempt_id>/` folder.
- **Layout:**
  ```
  <root>/<source>/<stream>/data/dt=<YYYY-MM-DD>/[p=<partition>/]win=<window_id>/att=<attempt_id>/part-00000.<ext>
  ```
  - `dt` is the window's start date in UTC, used for partition pruning.
  - `p=` appears only for matrix streams.
- **Updates to the same record across windows** are new versions, with `_due_op = update`. The `latest` view (`due query`, the Python API) picks the newest version per key by `(_due_cursor, _due_extracted_at)` and excludes keys whose newest row is a delete. For full-refresh streams, `latest` is the most recent window (LLD §4.5a).
- **Retention (`due prune`) is the only deletion path,** and it never deletes an attempt that a pointer references.

## Consequences
- Appends are cheap, the history is complete, and debugging is easy because every attempt can be inspected.
- Downstream tools must read the "latest per key" when they want current state. That's the normal pattern for raw zones, and DUE documents it.
- Small files from frequent runs are addressed by `due compact` in v2.
