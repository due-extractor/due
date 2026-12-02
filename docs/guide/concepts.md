# Concepts

## Project, sources and streams

A **project** is a folder:

```text
my-lake/
  due_project.yaml      project settings: profiles, destination, PII, alerts
  sources/
    github.yaml         one file per source (API)
    usgs.yaml
  hooks/                optional Python hooks, for auth, paging or parsing only
  .env                  optional, git-ignored: values for ${NAME} placeholders
```

- A **source** is one API: its base URL, auth, rate limit, retry and network settings.
- A **stream** is one dataset from that source: the request, where the records are, how it pages, the primary key, and whether it loads incrementally or as a full refresh. A stream becomes one table in the lake.
- **Selections** name what to run: `github` (every stream of a source), `github.issues` (one stream), or nothing (everything).

`due validate` checks the whole project without touching the network. `due config show github.issues` prints every effective setting for a stream and the layer it came from.

## Settings layers

Every setting has a built-in default, so a source file only says what differs. Later layers win:

1. DUE's built-in defaults (`defaults.yaml`, shipped with DUE);
2. `due_project.yaml`;
3. the selected **profile** in it;
4. the source file;
5. the stream;
6. environment variables named `DUE__SECTION__KEY`, for example `DUE__ENGINE__MEMORY=2GB`;
7. command-line options.

**Profiles** switch environments. A typical project lands NDJSON locally in `dev` and Parquet in S3 in `prod`:

```yaml
default_profile: dev
profiles:
  dev:
    destination: { url: "file://./lake", format: ndjson, compression: gzip }
  prod:
    destination: { url: "s3://acme-lake/raw", format: parquet, compression: zstd }
```

```console
due run --profile prod
```

## Placeholders and secrets

`${NAME}` is resolved once, when the project loads: from the environment, `.env`, the OS keyring (`${keyring:due/github}`) or a cloud secret manager (`${aws-sm:…}`, `${gcp-sm:…}`, `${azure-kv:…}`). `${NAME:-default}` gives a default.

- Fields that hold secrets (`token`, `password`, `client_secret`, `webhook`, `routing_key`) only accept references. A literal value there is a validation error.
- Secret values are redacted from every log line, error, report and recorded test response.
- A `params:` block can declare each placeholder: whether it's required, its type, a pattern, allowed values. `due validate --check-secrets` checks the real values without printing secrets.

`{{ … }}` is different: a sandboxed template evaluated at run time, for values such as `{{ window.start | iso }}` or `{{ today() - days(30) }}`. The [spec reference](../design/SPEC_V1.md) lists the context and filters.

## Runs, units and windows

`due run` plans before it fetches anything. The plan is a list of **units**: one per stream, matrix **partition** and **window**.

- A **window** is the slice of data one unit loads. An incremental stream's window runs from its watermark minus the lookback to now. A full-refresh stream's window is the day, the hour or the run (`full_refresh.grain`).
- A **partition** comes from `matrix`: for example one per repository, `repo=python__cpython`. Each partition has its own progress.
- Each attempt to load a window gets an **attempt id**. Committing it makes it the window's current data; an older attempt for the same window is superseded, never mixed in.

`due plan` shows the units, windows and estimated requests without running them. `due run --dry-run` does the same through the run command.

## The commit protocol

This is what makes DUE safe to kill and rerun (ADR-002):

1. Records are written to a staging folder for the attempt.
2. Integrity checks run on the complete attempt. A failing check stops here: nothing is published and the previous data stays current.
3. The staged files are published into `data/…/att=<attempt>/`.
4. The window's **current pointer** is switched to the new attempt with a conditional write. If another process got there first, this attempt is abandoned.
5. Only then does the stream's state (its watermark) advance, and it only ever moves forward.

A crash at any step leaves either the old data or the new data current, never a mix. The next run finishes or cleans up what was left, and resumes a half-loaded window from its last checkpoint where the paging style allows.

## The lake

```text
<lake root>/
  _due/runs/<run_id>.json, .html                 run summaries and reports
  <source>/<stream>/
    data/dt=<date>/[p=<partition>/]win=<window>/att=<attempt>/part-00000.parquet
    _rejected/dt=<date>/att=<attempt>/part-00000.ndjson    records DUE couldn't accept, with the reason
    _due/
      state/<partition>.json                     watermark, recent windows, history and cost
      current/<partition>/<window>.json          the attempt that is current for each window
      manifests/<attempt>.json                   files, counts, checks and fields of each attempt
      keys/…                                     the recent-key index and delete-detection key sets
      staging/, trash/                           in-flight and superseded attempts; never read these
      lock.json                                  held while a run loads the stream
```

Every record gets metadata columns: `_due_source`, `_due_stream`, `_due_partition`, `_due_window`, `_due_run_id`, `_due_attempt_id`, `_due_extracted_at`, `_due_cursor`, `_due_op` (`insert`, `update` or `delete`) and `_due_hash`.

**Reading the data.** A folder under `data/` can hold superseded attempts until they're pruned, so don't read `data/` blindly:

- `due query` reads only current attempts. The `<source>__<stream>__latest` view has one row per key: the newest by `_due_cursor`, then `_due_extracted_at`, without deleted keys. For full-refresh streams it's the newest snapshot.
- Other engines (Spark, DuckDB, a warehouse) should read the attempts named by `_due/current/**.json`.

### Cloud lakes

| Lake | URL | Extra |
|---|---|---|
| Amazon S3 | `s3://bucket/prefix` | `s3` |
| Google Cloud Storage | `gs://bucket/prefix` | `gcs` |
| Azure Data Lake Gen2 / Blob Storage | `abfs://container/prefix` (also `abfss://`, `az://`) | `azure` |

`storage_options` goes to the storage library (s3fs, gcsfs, adlfs) unchanged. Without credentials there, each one uses its cloud's usual chain: AWS profiles, environment variables and instance or task roles; Google application default credentials and workload identity; for Azure, `az login`, managed identity, or a service principal in `AZURE_CLIENT_ID` / `AZURE_TENANT_ID` / `AZURE_CLIENT_SECRET`. Azure always needs the storage account name:

```yaml
profiles:
  azure:
    destination:
      url: "abfs://lake/raw"
      format: parquet
      storage_options: { account_name: "mylakeaccount" }    # signs in with az login / managed identity
  azure_ci:
    destination:
      url: "abfs://lake/raw"
      format: parquet
      storage_options: { account_name: "mylakeaccount", sas_token: "${AZURE_LAKE_SAS}" }
```

Your identity needs read and write access to the data (on Azure, the *Storage Blob Data Contributor* role; owning the subscription isn't enough). The stream lock and manifests use the store's own conditional create (`If-None-Match` on S3 and Azure, a generation check on GCS), so runs on different machines or containers never load the same stream at once.

## Exit codes

| Code | Meaning |
|---|---|
| `0` | everything committed |
| `1` | a unit failed (an API error, a failed integrity check, a lock that couldn't be taken) |
| `2` | configuration error: nothing ran |
| `3` | a safety limit was reached |

Schedulers can act on these directly.
