# Integrity and PII

## Integrity: did DUE get everything?

These checks answer one question: did DUE extract everything the API had? They aren't business data-quality rules (those belong downstream, after transformation).

```yaml
integrity:
  reconcile_total:    { path: total_count, tolerance: 0, action: fail }   # fetched vs the API's own total
  min_records:        { value: 1, action: fail }                          # guard against a silent empty 200
  volume_collapse:    { lookback_runs: 7, min_ratio: 0.2, action: warn }  # far fewer records than usual
  max_rejected_ratio: { value: 0.01, action: fail }                       # too many records rejected
```

| Check | Fails when | On by default |
|---|---|---|
| `reconcile_total` | the records fetched differ from the API's reported total by more than `tolerance` | when the paginator has `total_path` or `total_pages_path` |
| `min_records` | fewer than `value` records came back | for full-refresh streams (an empty window is normal for incremental ones) |
| `volume_collapse` | fewer than `min_ratio` × the median of recent runs (needs 3 runs of history) | for full-refresh streams, as a warning |
| `max_rejected_ratio` | rejected records exceed this share | always, at 1% |

- **`action: fail`** blocks the commit. The previous data stays current, the watermark doesn't move, an `integrity.failed` alert fires and the run exits with code 1.
- **`action: warn`** commits and fires `integrity.warned` (or `volume.collapsed`).

**Always on, nothing to configure:**

- a repeated page, cursor or URL stops the stream (no endless loops, no silent duplicates);
- a record without its primary key, or without its cursor on an incremental stream, goes to `_rejected/` with the reason;
- a record that can't be parsed goes to `_rejected/`.

Rejected records are written in NDJSON under `<source>/<stream>/_rejected/` with `_due_reject_reason`, so nothing is silently dropped. Each run's manifest also lists the fields observed and their JSON types, for downstream tools.

## PII: protected before anything is written

```yaml
# due_project.yaml
pii:
  detect: [email, phone, card, token]   # also: ip
  default_action: hash                  # hash | mask | drop | allow
  salt: "${DUE_PII_SALT}"
```

```yaml
# per stream: explicit rules win over detection
pii:
  fields: { user.email: hash, phone: mask, ssn: drop, body: allow }
  detect: inherit            # inherit | [email, …] | none
```

| Action | Result |
|---|---|
| `hash` | salted SHA-256: the value is unreadable but stable, so joins and counts still work |
| `mask` | only the last 4 characters remain |
| `drop` | the field is removed |
| `allow` | kept as is |

- **Detection** scans every string value, including inside nested objects and lists. `email` and `token` are found inside free text; `phone`, `card` and `ip` must be the whole value, with checks (digit counts, a valid card checksum) to avoid false positives.
- **A detected field without a rule** gets `default_action`, and a `pii.detected` event tells you to make the choice explicit. Once a field is flagged, every later value of it in the run gets the same action.
- **Keys stay usable.** On the primary key and cursor fields, `mask` and `drop` become `hash`, so keys stay distinct.
- **Set a salt.** Hashing without one raises `pii.unsalted`. Keep the salt secret and stable: changing it changes every hash.
- **Everywhere DUE writes.** The same protection applies to rejected records and recorded test responses. `due preview` writes nothing and shows the values as the API returned them, on your own screen.
