# Running and operating

## Running

```console
due run                         # everything in the project
due run github                  # one source
due run github.issues usgs      # a stream and a source
due run --profile prod          # another profile
due run --dry-run               # plan only: units, windows, nothing fetched
```

`-C <folder>` (or `--project`) points at a project anywhere; by default it's the current folder. A run prints a table of its units (what was written, inserted, updated, skipped and rejected), the peak memory against the budget, any warnings and alerts, and where its report is.

## History, reports and comparisons

```console
due runs                        # recent runs: outcome, units, records, peak memory, time, alerts
due report <run_id> --open      # the run's HTML report
due diff <run_a> <run_b>        # keys added, removed and changed between two runs' data
due plan                        # what the next run would do, with estimated requests and time
```

The **HTML report** shows each unit with its window, counts, integrity results, memory, CPU, requests and 429s, and the run's events. With a cloud lake, `due report` downloads it first.

Every run also leaves a JSON summary in `_due/runs/<run_id>.json`, for your own monitoring.

## Querying the lake

With the `query` extra, `due query` runs DuckDB SQL over the lake's current data:

```console
due query "SELECT count(*) FROM github__issues"
due query "SELECT state, count(*) FROM github__issues__latest GROUP BY state"
```

| View | Contents |
|---|---|
| `<source>__<stream>` | every record in the current attempts of every window |
| `<source>__<stream>__latest` | one row per primary key: the newest version, without deleted keys (full refresh: the newest snapshot) |

`--format csv` or `--format json` prints machine-readable output, and `--latest` makes the plain view names show the latest version per key.

## Alerts

```yaml
alerts:
  branding: true
  channels:
    team:   { type: slack, webhook: "${SLACK_WEBHOOK}" }
    oncall: { type: pagerduty, routing_key: "${PD_KEY}" }
    mail:   { type: email, smtp: { host: smtp.example.com, port: 587, user: "${SMTP_USER}", password: "${SMTP_PASS}" },
              to: [data-team@example.com] }
  rules:
    - on: [run.failed, integrity.failed, limit.exceeded]
      channels: [team, oncall]
    - on: [integrity.warned, volume.collapsed, records.rejected, pii.detected]
      channels: [team]
      throttle: 6h
```

- **Channels:** `slack`, `teams`, `gchat`, `discord`, `pagerduty`, `webhook` (any URL, with optional headers) and `email` (SMTP).
- **Events:**
    - runs: `run.started`, `run.succeeded`, `run.failed`, `stream.failed`;
    - completeness: `integrity.warned`, `integrity.failed`, `volume.collapsed`, `records.rejected`;
    - requests: `limit.exceeded`, `page.poisoned`, `circuit.opened`;
    - locks and commits: `lock.skipped`, `lock.stale_taken`, `commit.superseded`;
    - PII: `pii.detected`, `pii.unsalted`.
- Each channel gets **one grouped message per run**. `throttle` holds back the same alert (same rule, event, stream and check) for that long.
- A channel that fails to deliver becomes a run warning; it never changes the run's outcome.

## Logs and telemetry

```yaml
observe:
  log_format: json                 # json | pretty
  report: true                     # HTML report per run
  otel: { enabled: true, endpoint: "http://localhost:4317" }        # needs the otel extra
  openlineage: { enabled: true, url: "${OPENLINEAGE_URL}" }
```

OpenTelemetry metrics include each unit's peak memory, CPU time, requests and 429s. OpenLineage events describe each run's inputs and outputs.

## Maintenance

```yaml
retention: { keep_days: 90, keep_runs: null }
```

```console
due prune --dry-run             # what retention would remove
due prune                       # apply it
```

`due prune` never touches an attempt that a window's current pointer references. It removes superseded attempts older than `keep_days` (or beyond `keep_runs` per window) and run summaries older than `keep_days`. With both unset, the default, it deletes nothing. Staging left by a crashed run is cleaned up, or resumed, by the next run of that stream.
