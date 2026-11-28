# ADR-005: fsspec as the single storage layer

**Status:** Accepted · 2026-11-27

## Context
v1 must support local disk, S3, GCS and ADLS Gen2. A separate code path per cloud would multiply bugs and test effort.

## Decision
- **All lake I/O goes through `fsspec`:** `file://`, `s3://` (s3fs), `gs://` (gcsfs) and `abfs://` (adlfs). Cloud backends are optional extras.
- **A thin `LakeFS` adapter adds the few operations fsspec lacks or implements inconsistently.**
  - `put_if_absent(path, bytes)`: conditional create, used by locks. It maps to:
    - S3: `If-None-Match: *`
    - GCS: `ifGenerationMatch=0`
    - ADLS: `If-None-Match: *`
    - local: `O_EXCL`
  - `put_if_match(path, bytes, version)`: optimistic update, used for state and pointers, through ETag or generation.
  - `publish(src, dst)`: an atomic rename where the backend supports it, otherwise a server-side copy followed by a delete.
- **Auth is each backend's native credential chain:** AWS profiles and roles, GCP ADC and workload identity, Azure `DefaultAzureCredential`. Explicit keys are allowed only through `${secret}` references.

## Consequences
- Tests run against `file://` and fsspec's `memory://` for speed. A cloud e2e tier runs on demand against real buckets.
- A new backend means a new fsspec URL plus a conformance test of the `LakeFS` operations.

## Implementation note (M4, 2026-11-28)
- The adapter is `due.lake.store.Store`. `LocalStore` serves `file://` and `FsspecStore` serves every other URL.
- `put_if_match` compares a sha256 of the current bytes, then writes. It's not atomic on its own; it is safe because the stream's lease lock (ADR-006) allows one writer per stream.
- `create_exclusive`, which the lease lock relies on, is truly conditional on local disk (`O_EXCL`) and on S3 (`If-None-Match: *`).
- On GCS and ADLS, 0.3 falls back to check-then-write. That's safe when one runner per stream holds the lock at a time (the normal scheduled setup), but not for two hosts racing for the same stream. Native `ifGenerationMatch=0` (GCS) and `If-None-Match` (ADLS) are tracked for 0.5.
- Publishing on object stores is copy + delete, not an atomic rename. That's acceptable because readers follow the pointer, which flips only after publishing has finished (ADR-002). Crash recovery rolls back an attempt that published but never flipped the pointer.
- Tests run every backend path on `memory://`.
- A real GCS bucket was tested end to end on 2026-11-28, with gcsfs and a session token passed as `storage_options.token: ${…}`. That covered runs, reruns, crashes at every commit step, backfill and prune. S3 and ADLS haven't been run against real buckets yet.
