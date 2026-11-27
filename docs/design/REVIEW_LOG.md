# Design Review Log

<sub>DUE · by Abhishek Manjunatha</sub>

## Round 1: self-review by Claude · 2026-11-27

Method:
- cross-document consistency check
- scenario walk-through: rerun, crash, backfill, parallel partitions, deletes, memory budget
- every YAML example parsed

| ID | Severity | Finding | Resolution | Where |
|---|---|---|---|---|
| R1-00 | High | The `checks` blocks mixed list items with an `action:` key, which is invalid YAML (it failed to parse). | Changed the structure to `action:` + `rules:`, with per-rule override as `{ rule…, action: … }`. | SPEC §3.8, all samples |
| R1-01 | **Critical** | **A rerun could erase data.** The lookback key index is updated on commit, so re-running the same window classified every record as an exact duplicate and landed nothing. The empty attempt then *replaced* the good one. This broke G2. | Windows now get a monotonic `seq` per partition. Index entries are tagged with the `seq` that landed them, a unit consults only entries from **earlier** windows, and commit replaces its own seq's entries. | LLD §4.1, §4.2, §4.3, §4.4 |
| R1-02 | High | It was unclear whether `primary_key` and `cursor_field` named fields before or after `transform`. A `flatten` turns `properties.updated` into `properties__updated`, so the USGS sample would have broken. | Rule: keys, cursor and parent key use **raw** paths and are read before transform. Checks and PII use **transformed** names. `due validate` checks both. | SPEC §3, HLD §3, LLD §4.2 |
| R1-03 | High | "latest_wins" dedup inside an attempt is impossible while streaming, because the earlier version may already be flushed to a part file. | Streaming-safe rule: exact duplicates are skipped, and changed versions are written as `update`. Added the `_due_cursor` metadata column, and the `latest` view orders by `(_due_cursor, _due_extracted_at)`. | LLD §4.2, §4.5a, ADR-003, ADR-007, SPEC §4 |
| R1-04 | High | Matrix partitions run in parallel but shared one `state.json`. Their conditional writes would have conflicted, aborting commits. | State split into **one file per partition** (`state/<partition>.json`). The key index is also per partition. | LLD §5, HLD §8, ADR-006, ADR-002 |
| R1-05 | Medium | The overlap key index would have dropped unchanged rows from **full-refresh** snapshots, leaving them incomplete. The `latest` view semantics for full refresh were undefined. | The index applies to incremental streams only. `latest` for full refresh is the most recent window. | LLD §4.4, §4.5a |
| R1-06 | Medium | Delete detection "runs as a full snapshot", which would have re-landed the whole table every week (a duplicate flood). | The snapshot pass is a separate unit that **writes tombstones only** and stores key sets. `plan` and `doctor` show its cost. | LLD §4.5 |
| R1-07 | Medium | Child streams had no defined ordering or input source relative to the parent. | The parent runs first, and the child reads what the parent committed in the same run (or the parent's `latest` view when the parent isn't selected). Child windows are aligned to parent windows. | LLD §4.1, §4.5b, HLD §7.3 |
| R1-08 | Medium | The memory budget was inconsistent: dedup kept 2M keys in memory and the index up to 5M rows, which conflicts with the 200 MB target (NFR2). | In-memory limits are now 500k for both, with SQLite spill beyond that. Parquet row groups are capped at 64 MB. | ADR-003, LLD §4.4 |
| R1-09 | Low | Re-running or backfilling an old window could have moved the watermark **backwards**. | `state.advance` only raises the watermark (max). | LLD §4.1, ADR-002 |
| R1-10 | Low | The freshness check on epoch-ms fields was ambiguous. | `freshness` accepts `type:` (and auto-detects by default). Fixed in the USGS sample. | SPEC §3.8, `usgs.yaml` |

**Accepted trade-offs (documented, no change):**
- **Readers that list files may see a brief gap during a rerun on S3 or GCS** (ADR-002). Readers that use pointers are atomic, and Delta/Iceberg in v2 removes the gap.
- **Backfills of very old windows may produce exact duplicates at window edges,** once the overlap index for that period has been pruned. The `latest` view still resolves correctly.

---

## Round 2: Abhishek Manjunatha · 2026-11-27

| ID | Feedback | Resolution |
|---|---|---|
| R2-01 | Business DQ/DV doesn't belong in extraction; ETL handles it. Is reconciliation enough? | Removed all business DQ/DV rules. Kept a small set of **extraction-integrity** checks that only the extractor can do: pagination integrity, required key and cursor, `reconcile_total`, `min_records`, `volume_collapse`, `max_rejected_ratio` (SPEC §3.8, LLD §4.8). |
| R2-02 | Schema drift can be handled in ETL. | Removed the schema registry, drift alerts and contracts. The manifest lists observed fields, informational only (LLD §4.9). |
| R2-03 | No hard-coding unless required. | NFR9 + **ADR-011**: a single `defaults.yaml`, `due config show`, CI lint, and an explicit allow-list (LLD §5a). |
| R2-04 | No ETL work: just a dynamic extractor. | Removed the `transform` section and transform hooks. Records land exactly as returned, plus `_due_*` metadata. PII is kept as the one deliberate exception (approved). |

**Superseded by Change 5:**
- R1-00: the `checks` structure no longer exists.
- R1-02: there's no transform, so every field path refers to the record as returned.
- R1-10: freshness was removed.

R1-01 and R1-03 to R1-09 stand.

**Status:** all round-2 items are resolved. **The design was approved and spec v1 frozen on 2026-11-27.**

---

## Round 2 reviewer checklist (kept for reference)

### Reviewer checklist
Product fit:
- [ ] Does the [spec reference](SPEC_V1.md) read as something a data engineer could write without docs open? Compare with the [samples](../../connectors/sources/).
- [ ] Does the [UI wizard](UI_WIREFRAMES.md) feel truly no-code for a non-engineer?
- [ ] Are the CLI command names (LLD §7) intuitive?

Behaviour:
- [ ] Is the rerun behaviour right for your use cases? A rerun replaces the window; it never adds to it (ADR-002, LLD §4.3–4.4).
- [ ] Is `gap_first` acceptable as the default for readers that list files? It means a brief gap rather than duplicates.
- [ ] Is the `latest` view semantics correct for how you'd consume the raw zone (LLD §4.5a)?
- [ ] Are the defaults sensible? `lookback: 1h`, `safety_lag: 1m`, part size of 100k rows or 128 MB, lock `wait` with a 15-minute TTL.

Platform:
- [ ] Is the lake layout (HLD §8) workable with your downstream tools, such as BigQuery external tables or Spark?
- [ ] Is Starlette + htmx for the UI, with no build step, OK with you (ADR-008)?
- [ ] Is the core dependency list OK (ADR-009)?

Record feedback as R2-xx rows in the format above. When the rows are resolved, the design is approved and spec v1 is frozen.
