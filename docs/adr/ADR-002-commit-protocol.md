# ADR-002: Commit protocol, windows and `_current` pointers

**Status:** Accepted · 2026-11-27 · Implements guarantees G1, G2, G3 and G6

## Context
Retries and reruns in custom scripts cause duplicates, partial files and watermarks that run ahead of the data (legacy defect D3). Object stores (S3, GCS) have no atomic directory rename.

## Decision
1. **Window.** Every unit of work is a `(stream, partition, window)`. The window is frozen when the run is planned and recorded in the manifest, which makes reruns deterministic.
   - **Incremental streams:** the window is `[watermark − lookback, plan_time − safety_lag)`. The upper bound is also applied client-side, so records changed during the run fall into the *next* window.
   - **Full-refresh streams:** the window is the snapshot grain (`day`, `hour` or `run`).
2. **Attempt.** Each execution of a window is an attempt with a ULID `attempt_id`. Its parts are written to `_due/staging/<attempt_id>/`, which is outside the readable `data/` tree.
3. **Commit, in this order:**
   1. Verify the parts (counts and checksums), then write the attempt manifest with `status = staged`.
   2. If a current attempt exists for this window, move its parts out of `data/` into `_due/trash/`. With the default `supersede_order: gap_first`, readers that list files see a brief gap, never duplicates.
   3. Publish the parts into `data/…/att=<attempt_id>/`. This is a rename on local disk and on ADLS with hierarchical namespace, and a server-side copy followed by a delete on S3 and GCS.
   4. Write `_due/current/<partition>/<window_id>.json`, the pointer, using a conditional write.
   5. Mark the manifest `committed` and the old one `superseded`.
   6. **Last:** advance the partition state file `state/<partition>.json` with a conditional write on its generation. The watermark only ever increases.
4. A crash before step 4 leaves the old pointer and the old state in place, and the attempt is cleaned up as an orphan. A crash between steps 4 and 6 is detected on the next run: the pointer is ahead of the state, so the state is rolled forward from the committed manifest.

## Consequences
- **Readers that use manifests or pointers get atomic replacement.** That covers `due query`, the `latest` view, and future Delta/Iceberg adapters.
- **Readers that list files** (plain Spark or Athena over `data/`) are atomic for the common case, the first commit of a window. On a rerun they see a short gap. This is documented, and table formats in v2 remove it.
- Server-side copy costs one extra operation per part on S3 and GCS. Part files are large (ADR-003), so the count stays small.
- An idempotency test suite kills the process at every step and asserts G1–G7.
