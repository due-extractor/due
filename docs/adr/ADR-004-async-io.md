# ADR-004: Async I/O instead of threads

**Status:** Accepted · 2026-11-27 · Fixes D4

## Context
The legacy parallel mode shared mutable stats and watermarks across threads without locks. Extraction is network-bound.

## Decision
- **One asyncio event loop per run,** using the `httpx.AsyncClient` HTTP client.
- **Concurrency is bounded at three levels:**
  - `run.max_concurrency`: total in-flight streams and partitions.
  - per-host connection limits, from `source.rate_limit.max_concurrency`.
  - per-stream fan-out limits (`child.max_concurrency`).
- **Each unit of work owns an immutable `RunContext` and a private `StreamStats`.** Results are merged once, by the runner, after the units finish. No mutable state is shared between units.
- **Sequential work stays sequential:** pagination inside one partition is inherently ordered, so it runs in order.

## Consequences
- No locks are needed in the engine, and race conditions go away by construction.
- Hooks may be sync or async. Sync hooks run in a thread.
- The Python API exposes `due.run()` (sync wrapper) and `due.arun()` (async).
