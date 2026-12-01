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
- **Superseded in part by [ADR-012](ADR-012-resource-aware-execution.md) (2026-12-01):** the fixed 200 MB target becomes a per-process memory budget (`engine.memory`), with recorded per-table costs and resource-aware scheduling. The streaming design here is unchanged.
- The target is memory under 200 MB regardless of source size. It is verified by a perf test of 1M records.
- Spill to SQLite uses only the standard library, so there's no new dependency.

## Implementation notes (1.0 hardening, 2026-11-28)
The perf tier (`tests/perf/`, `pytest -m perf`) found that M1–M8 had not met this ADR. On Windows, 1M records peaked at 325 MB as NDJSON and 638 MB as Parquet:
- `engine.dedup_memory_records` and `engine.keyindex_memory_rows` were declared but unused. The dedup map was an unbounded dict (about 190 bytes per key).
- Every resume checkpoint re-serialised the whole dedup map into `seen.json`.
- The key index kept every row as a dict and copied every landed key at commit.
- The Parquet and Avro finalisers loaded a whole part (up to 100k records) as Python objects.

Fixed:
- **`due.run.spill.SpillMap`:** a string-keyed map that moves to a temp SQLite file (standard library, journal off) once it passes its limit. It holds the attempt's dedup map (`dedup_memory_records`) and the key index's earlier-window lookup (`keyindex_memory_rows`). Spill files live in the unit's local staging folder and are closed before the folder is removed.
- **Checkpoints** write only the keys added since the previous one (`seen-<n>.json`, listed in the checkpoint as `seen_segments`). Resume replays them in order, and still reads the single `seen.json` that 0.9 wrote.
- **The key index file** is kept compressed and streamed when saving. The window's own keys are read straight from the dedup map.
- **Parquet** is written in three streamed passes:
  - field kinds;
  - the unified Arrow schema (`promote_options="permissive"`);
  - the write itself: batches of `internal.lake.convert_batch_rows` (2,000, measured), each flushed as a row group once the pending Arrow data reaches `parquet_row_group_bytes`.

  So a row group is never smaller than one conversion batch. Freed Arrow memory goes back to the OS after each part. **Avro** streams in two passes.
- **`engine.parquet_row_group_bytes`** is now honoured. The writer used to read the built-in default and ignore the project's value. The budget is measured in Arrow (uncompressed) bytes, not JSON bytes.
- **Dedup values are compact:** the hash prefix alone when a record has no cursor (most full-refresh streams), `[prefix, cursor]` otherwise. That's about 120 bytes per in-memory key instead of 190, so the 500k default is close to the "about 60 MB" above.
- **Defaults retuned from measurement.** A Parquet row group is buffered whole, as Arrow data plus encoded pages, about twice its budget: PyArrow can't stream batches into one open row group. 64 MB groups and 500k in-memory keys therefore don't fit 200 MB together. The new defaults:
  - `parquet_row_group_bytes`: 16 MB of Arrow data, about 4–6 MB compressed.
  - `dedup_memory_records` and `keyindex_memory_rows`: 200k each.

  Spilling to SQLite cost little throughput in the measurements.
- **Arrow allocator:** PyArrow's default pool (mimalloc) keeps freed buffers, which measured about 35 MB more per part on Linux. Parquet parts are now written with Arrow's system allocator. It is switched in for the conversion and restored afterwards (reference-counted across threads), so other PyArrow users in the process, such as DuckDB, keep their pool.
