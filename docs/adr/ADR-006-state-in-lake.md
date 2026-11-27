# ADR-006: State, locks and manifests live in the lake

**Status:** Accepted · 2026-11-27 · Implements G3, G4 and G7

## Context
"Lightweight" rules out a database or a server. State kept on one machine's disk breaks as soon as the job moves (laptop → VM → container).

## Decision
- **Everything DUE needs to resume is stored under `<stream>/_due/`, next to the data:**
  - `state/<partition>.json`: watermark, generation, window sequence numbers and attempts. There's **one file per partition**, so matrix partitions committing in parallel never conflict on a shared state file.
  - `current/<partition>/<window_id>.json`: pointers to the committed attempt for each window.
  - `manifests/<attempt_id>.json`: what each attempt wrote.
  - `keys/<partition>/recent.ndjson.gz`: key → hash index for the lookback overlap, tagged with each window's sequence number (G4).
  - `keys/<partition>/snapshot-<seq>.ndjson.gz`: key sets for delete detection.
  - `lock.json`: the lease lock.
- **Locking uses a lease:** `put_if_absent(lock.json)` with `{owner, run_id, acquired_at, expires_at}`.
  - The owner renews the lease every `ttl/3`.
  - Another run either **waits** (polling until `lock.wait_timeout`) or **skips** (exits 0 with a `lock.skipped` event), as configured.
  - An expired lease can be taken over through `put_if_match`.
  - `due unlock` force-releases a lock after confirmation.
- **Updates to state and pointers use `put_if_match`** (optimistic concurrency). A conflict means another writer won, so the run aborts that unit without committing anything.
- Project-level run summaries go to `<root>/_due/runs/<run_id>.json` for `due runs` and the UI.

## Consequences
- Running DUE from a different machine just works: point it at the same lake.
- Locks and state are only as strong as the backend's conditional writes. All four v1 backends support them, and a conformance test verifies this.
- On a local filesystem used by several machines (an NFS share), `O_EXCL` semantics are best effort. This is documented.
