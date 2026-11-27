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
