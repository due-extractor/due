# DUE
<sub>by Abhishek Manjunatha</sub>

**Declarative Universal Extractor.** Extract from any API and land it in your data lake, with no custom scripts.

You describe an API in a short YAML file: where it is, how to authenticate, how it pages, and what identifies a record. DUE does the rest. It handles retries, rate limits, incremental windows, deduplication, integrity checks and PII protection, and commits each load atomically to local storage, S3, GCS or Azure Data Lake.

```yaml
# sources/usgs.yaml: USGS earthquakes, loaded incrementally (only what changed since the last run)
spec_version: 1
source:
  name: usgs
  base_url: https://earthquake.usgs.gov/fdsnws/event/1
  rate_limit: { requests_per_second: 1 }
streams:
  earthquakes:
    request: { path: /query, params: { format: geojson, orderby: time-asc } }
    records: features
    primary_key: id
    paginate: { type: offset_limit, offset_param: offset, limit_param: limit, limit: 2000, start: 1 }
    incremental:
      cursor_field: properties.updated   # a path into the record as the API returns it
      cursor_type: epoch_ms
      param: updatedafter                # the API filters by it, so each run fetches only changes
      param_format: iso
      start: "{{ today() - days(30) }}"
      lookback: 30m
```

```console
$ due run usgs
```

## Why DUE

- **Declarative.** One YAML file per API. There's no code to maintain, and `due validate` checks every file before anything runs, with the line number and a "did you mean" for typos.
- **Correct under failure.** Every load is staged and then committed atomically. A crash, a kill or a failed integrity check leaves the previous data current. Nothing half-written is ever visible, and the watermark only moves after a commit. Reruns and backfills replace a window instead of duplicating it.
- **Incremental without duplicates.** Lookback windows catch late updates, and an index of recent keys skips records the lake already has. A record that changed lands as an update.
- **Resilient.** Rate limits shared by every DUE process on a machine, retries with backoff, a circuit breaker, page retries, another whole attempt for a stream that keeps failing (resuming from its checkpoint), and safety limits.
- **Honest about completeness.** Integrity checks compare what DUE fetched with what the API reported, catch empty and collapsing loads, and quarantine bad records in `_rejected/` with the reason.
- **Private by default.** PII-looking values are detected and hashed before anything is written. Secrets are only ever references (`${…}`, the OS keyring or a cloud secret manager) and are redacted from every log and error.
- **Sized by evidence.** Each table's memory, CPU and requests are measured on every run. A memory budget keeps a run inside its container, and the Airflow export sizes each task from those measurements.
- **EL only.** Records land exactly as the API returned them, plus a few `_due_*` metadata columns. Transformation belongs downstream (dbt, Spark, your warehouse).

## What it handles

| | |
|---|---|
| **APIs** | REST, GraphQL, SOAP/XML, file downloads, asynchronous report APIs (create → poll → download), child streams (one request per parent record) |
| **Auth** | API key, bearer, basic, OAuth2 client credentials, login chains, custom Python hooks |
| **Paging** | page number, offset/limit, cursor, next URL, Link header, time windows, custom hooks; every style guarded against loops |
| **Formats in** | JSON, NDJSON, CSV/TSV, XML, Excel, Parquet, Avro, text, zip and gzip archives |
| **Lake** | local folders, S3, GCS, Azure (ADLS); NDJSON, CSV, Parquet or Avro; gzip, zstd or snappy |
| **Runs on** | Linux, Windows and macOS, Python 3.12 to 3.14; cron, Windows Task Scheduler, Airflow, GitHub Actions, Cloud Scheduler or EventBridge |

## Where to start

1. [Install DUE](guide/install.md).
2. [Build your first project](guide/first-project.md) from a public API in a few minutes.
3. Read the [concepts](guide/concepts.md), then the guide for what you need.

The [spec reference](design/SPEC_V1.md) and the [field reference](design/SPEC_V1_FIELDS.md) describe every setting, and the [CLI reference](reference/cli.md) every command.
