# Incremental loads

A stream is either **incremental** (each run fetches what changed since the last one) or **full refresh** (each run takes a complete snapshot). Use incremental whenever the API can filter by a "changed since" value. It is far cheaper, and it gives you a change history.

## Full refresh

```yaml
full_refresh: { grain: day }    # day | hour | run
```

The grain names the window: all runs on the same day (or hour) replace that day's snapshot, and `run` keeps every run's snapshot. The `latest` view shows the newest snapshot.

## Incremental

```yaml
incremental:
  cursor_field: updated_at        # path into the record as the API returns it
  cursor_type: iso8601            # iso8601 | epoch | epoch_ms | int | date
  param: since                    # request parameter that receives the window start
  param_format: iso               # iso | epoch | date('%Y-%m-%d')
  end_param: null                 # set it if the API also takes an upper bound
  start: "{{ today() - days(30) }}"   # where the first run starts
  lookback: 1h                    # re-read this much before the watermark on every run
  safety_lag: 1m                  # don't read closer to "now" than this
  window_size: null               # e.g. 1d: split long ranges into daily windows
```

Each run plans one window from `watermark − lookback` to `now − safety_lag`. The **watermark** is the highest cursor value committed so far; it's stored in the lake (`_due/state/`) and only ever moves forward, after a successful commit.

- **`lookback`** catches records that were updated late or arrived out of order. The overlap is re-read on every run, but not re-landed: an index of the keys DUE landed recently (with a hash of each record) skips exact duplicates, and a record whose content changed lands as an `update`.
- **Without `param`**, the API is read in full and DUE keeps only the records inside the window. That works, but it costs a full read every run; `due doctor` warns about it.
- **Integer cursors** (ids that only grow) take the window `[watermark, ∞)`. A rerun of that window replays the same range.
- **`window_size`** splits a long range, such as the first run's backfill, into windows that commit one by one. A failure loses at most one window's work.

Records missing the primary key or the cursor field don't vanish: they go to `_rejected/` with the reason, and count towards the rejected-records check.

## Deletes

Most APIs never say a record was deleted. DUE can find out by comparing key sets:

```yaml
deletes: { mode: snapshot_diff, every: 7d }
```

Every 7 days the plan adds a snapshot unit that lists every key without re-landing unchanged records. Keys that disappeared since the previous snapshot land as **tombstones** (`_due_op: delete`), and the `latest` view drops them. The first snapshot only records the key set. `due plan` shows the extra requests the snapshot costs.

## Backfills

```console
due backfill github.issues --from 2026-11-01 --to 2026-11-08
```

A backfill loads an explicit range. Existing windows in that range are replaced, not duplicated, and the watermark doesn't move back. Before landing, a backfill also checks the lake itself, so records already stored in other windows aren't landed again.

## Reruns and retries

- `due retry <run_id>` reruns only the units that failed in that run, with the same frozen windows.
- Running a window again replaces it: the new attempt becomes current only once it commits, and the old one is moved aside (`due prune` removes it later).
- A window that failed half-way resumes from its last checkpoint, so finished pages aren't fetched again. This works for REST, GraphQL, SOAP and file streams, except child streams and `time_window` paging, which start the window again.

## Inspecting and resetting progress

```console
due state show github.issues               # watermark, recent windows, history
due state reset github.issues              # the next run starts from incremental.start; data stays (asks first)
due unlock github.issues                   # release a lock left by a killed run (asks first)
```
