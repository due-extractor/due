# ADR-003: Streaming pipeline with bounded part files

**Status:** Accepted · 2026-11-27 · Fixes D8, implements NFR2

## Context
The legacy extractor kept every record in memory (`all_records`). Sources range from 10 rows to tens of millions.

## Decision
- Each stream is a chain of **async generators**: pages → records → required-field check → CDC filter → metadata → PII → dedup → writer. There is no transform stage, because DUE is EL only. No stage holds more than one page plus one open part buffer.
- Part files roll over at `part_max_records` (default 100,000) or `part_max_bytes` (default 128 MB, measured before compression), whichever comes first. Too-small files are avoided: each attempt makes at most one part smaller than the limit.
- CPU-heavy encoding (Parquet, Avro, compression) runs through `asyncio.to_thread`, so the event loop keeps fetching.
- **Deduplication within an attempt** uses a key → hash map. Above `dedup_memory_records` (default 500k, about 60 MB) it spills to an on-disk SQLite file in the temp folder. The lookback key index follows the same rule (`keyindex_memory_rows`, default 500k).
- **Parquet writers** use row groups of at most 64 MB, so the encoder buffer stays inside the memory budget.
- **Dedup is streaming-safe.** Already-written rows are never revisited. A changed version of a key seen earlier in the same attempt is written again as `_due_op = update`, and the `latest` view resolves it by `_due_cursor` (LLD §4.5a).
- Large file downloads are streamed to a temp file, then decoded in streaming mode (CSV, NDJSON, XML iterparse, Parquet row groups).

## Consequences
- The target is memory under 200 MB regardless of source size. It is verified by a perf test of 1M records.
- Spill to SQLite uses only the standard library, so there's no new dependency.
