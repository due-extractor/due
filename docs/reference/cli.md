# CLI reference

<sub>DUE · by Abhishek Manjunatha</sub>

> Generated from the CLI itself (`python tools/gen_cli_reference.py`). The same text is in `due <command> --help`.

Every command takes `--project`/`-C` for the project folder (default: the current folder) where it applies. Exit codes: `0` success, `1` a run or check failed, `2` configuration error, `3` a safety limit was reached.

## `backfill`

Re-extract an explicit time range. Existing windows are replaced; the watermark never moves back.

```
due backfill <selection> [options]
```

| Argument | Required | Type | Description |
|---|---|---|---|
| `selection` | yes | text | Incremental stream, as 'source.stream'. |

| Option | Type | Default | Description |
|---|---|---|---|
| `--from` | text |  | Start (ISO date/time, UTC), inclusive. **(required)** |
| `--to` | text |  | End (ISO date/time, UTC), exclusive. **(required)** |
| `--project`, `-C` | path | `.` | Project directory. |
| `--profile`, `-p` | text |  | Profile to use. |
| `--dry-run` | flag |  | Plan the windows; fetch nothing. |

## `config`

Inspect effective settings and where each value comes from.

## `config show`

Show effective settings and the layer each value came from (defaults, project, profile, …).

```
due config show [selection] [options]
```

| Argument | Required | Type | Description |
|---|---|---|---|
| `selection` | no | text | Nothing (project), 'source', or 'source.stream'. |

| Option | Type | Default | Description |
|---|---|---|---|
| `--project`, `-C` | path | `.` | Project directory. |
| `--profile`, `-p` | text |  | Profile to use. |

## `diff`

Row-level differences between the attempts two runs committed: keys added, removed and changed.

```
due diff <run_a> <run_b> [selection] [options]
```

| Argument | Required | Type | Description |
|---|---|---|---|
| `run_a` | yes | text | Older run id (see `due runs`). |
| `run_b` | yes | text | Newer run id. |
| `selection` | no | text | Limit to one stream, 'source.stream'. |

| Option | Type | Default | Description |
|---|---|---|---|
| `--project`, `-C` | path | `.` | Project directory. |
| `--profile`, `-p` | text |  | Profile to use. |
| `--json` | flag |  | Machine-readable output. |

## `discover`

Sample a few pages: list the fields found and suggest primary_key, cursor_field and PII rules.

```
due discover <selection> [options]
```

| Argument | Required | Type | Description |
|---|---|---|---|
| `selection` | yes | text | Stream to sample, as 'source.stream'. |

| Option | Type | Default | Description |
|---|---|---|---|
| `--project`, `-C` | path | `.` | Project directory. |
| `--profile`, `-p` | text |  | Profile to use. |
| `--pages` | integer |  | Pages to sample. |

## `doctor`

Live checks: auth, records, key/cursor, pagination ends, page overlap, stable order, rate headroom.

```
due doctor <selection> [options]
```

| Argument | Required | Type | Description |
|---|---|---|---|
| `selection` | yes | text | Stream to check, as 'source.stream'. |

| Option | Type | Default | Description |
|---|---|---|---|
| `--project`, `-C` | path | `.` | Project directory. |
| `--profile`, `-p` | text |  | Profile to use. |

## `init`

Create a project, or draft a source from a URL, curl, HAR, Postman or OpenAPI (secrets → ${…}).

```
due init [directory] [options]
```

| Argument | Required | Type | Description |
|---|---|---|---|
| `directory` | no | path | Project directory (created if missing). |

| Option | Type | Default | Description |
|---|---|---|---|
| `--from-url` | text |  | Draft a stream from one API URL. |
| `--from-curl` | text |  | Draft from a curl command (quote it). |
| `--from-har` | path |  | Draft from a browser HAR file. |
| `--from-postman` | path |  | Draft from a Postman collection. |
| `--from-openapi` | text |  | Draft from an OpenAPI file or URL. |
| `--name` | text |  | Source name (default: from the host or title). |
| `--probe`, `--no-probe` | flag |  | Call the URL once to suggest records, keys and pagination. |
| `--force` | flag |  | Overwrite an existing source file. |

## `migrate`

Upgrade spec files to the current spec_version, keeping comments (NFR8).

```
due migrate [options]
```

| Option | Type | Default | Description |
|---|---|---|---|
| `--project`, `-C` | path | `.` | Project directory. |
| `--check` | flag |  | Change nothing; exit 1 if any file needs migrating (for CI). |

## `plan`

Show the units and windows a run would process, with estimated requests and time (from history), and the orchestrator slots each table needs on this machine (ADR-012).

```
due plan [selection]… [options]
```

| Argument | Required | Type | Description |
|---|---|---|---|
| `selection` | no | text, repeatable | Sources or streams (default: all). |

| Option | Type | Default | Description |
|---|---|---|---|
| `--project`, `-C` | path | `.` | Project directory. |
| `--profile`, `-p` | text |  | Profile to use. |
| `--json` | flag |  | Machine-readable: capacity and slots per table (orchestrators). |
| `--capacity` | text | `auto` | 'auto' (detect this machine) or memory=<size>,cpus=<n>. |
| `--output`, `-o` | path |  | With --json: write here. |

## `preview`

Fetch the first records of a stream from the live API. Nothing is written.

```
due preview <selection> [options]
```

| Argument | Required | Type | Description |
|---|---|---|---|
| `selection` | yes | text | Stream to preview, as 'source.stream'. |

| Option | Type | Default | Description |
|---|---|---|---|
| `--project`, `-C` | path | `.` | Project directory. |
| `--profile`, `-p` | text |  | Profile to use. |
| `--limit`, `-n` | integer |  | Records to fetch. |
| `--partition` | text, repeatable |  | Matrix partition, e.g. repo=python/cpython. |
| `--json` | flag |  | Print records as NDJSON. |

## `prune`

Apply `retention` (keep_days / keep_runs): remove superseded attempts and old run summaries.

```
due prune [options]
```

| Option | Type | Default | Description |
|---|---|---|---|
| `--project`, `-C` | path | `.` | Project directory. |
| `--profile`, `-p` | text |  | Profile to use. |
| `--dry-run` | flag |  | List what would be removed. |

## `query`

SQL over the lake's current data with DuckDB (needs due-extractor[query]).

```
due query <sql> [options]
```

| Argument | Required | Type | Description |
|---|---|---|---|
| `sql` | yes | text | SQL over views like github__issues and github__issues__latest. |

| Option | Type | Default | Description |
|---|---|---|---|
| `--project`, `-C` | path | `.` | Project directory. |
| `--profile`, `-p` | text |  | Profile to use. |
| `--latest` | flag |  | Plain view names show the latest version per key. |
| `--format` | text | `table` | table \| csv \| json |

## `report`

Print where a run's HTML report is (downloading it from a cloud lake), optionally open it.

```
due report <run_id> [options]
```

| Argument | Required | Type | Description |
|---|---|---|---|
| `run_id` | yes | text | Run whose HTML report to show (see `due runs`). |

| Option | Type | Default | Description |
|---|---|---|---|
| `--project`, `-C` | path | `.` | Project directory. |
| `--profile`, `-p` | text |  | Profile to use. |
| `--open` | flag |  | Open it in the browser. |

## `retry`

Re-run only the failed units of a previous run, with their original (frozen) windows.

```
due retry <run_id> [options]
```

| Argument | Required | Type | Description |
|---|---|---|---|
| `run_id` | yes | text | Run whose failed units to re-run. |

| Option | Type | Default | Description |
|---|---|---|---|
| `--project`, `-C` | path | `.` | Project directory. |
| `--profile`, `-p` | text |  | Profile to use. |

## `run`

Extract streams into the lake.

```
due run [selection]… [options]
```

| Argument | Required | Type | Description |
|---|---|---|---|
| `selection` | no | text, repeatable | Sources or streams, e.g. 'github' or 'github.issues' (default: all). |

| Option | Type | Default | Description |
|---|---|---|---|
| `--project`, `-C` | path | `.` | Project directory. |
| `--profile`, `-p` | text |  | Profile to use. |
| `--dry-run` | flag |  | Plan units and windows; fetch nothing. |

## `runs`

Run history from the lake: outcome, units, records written and alerts sent.

```
due runs [options]
```

| Option | Type | Default | Description |
|---|---|---|---|
| `--project`, `-C` | path | `.` | Project directory. |
| `--profile`, `-p` | text |  | Profile to use. |
| `--limit`, `-n` | integer |  | Most recent runs to list. |

## `schedule`

Register runs with cron / Task Scheduler, or export orchestrator templates (ADR-010).

## `schedule add`

Register `due run <target>` with the OS scheduler (crontab, or Task Scheduler on Windows).

```
due schedule add <target> [options]
```

| Argument | Required | Type | Description |
|---|---|---|---|
| `target` | yes | text | What to run: 'all', a source or 'source.stream'. |

| Option | Type | Default | Description |
|---|---|---|---|
| `--cron` | text |  | Cron expression, e.g. "15 6 * * *" (daily 06:15). **(required)** |
| `--project`, `-C` | path | `.` | Project directory. |
| `--profile`, `-p` | text |  | Profile to use. |
| `--dry-run` | flag |  | Show what would be registered. |

## `schedule export`

Write a ready-to-commit scheduler template that calls `due run`. Airflow: one task per table in a pool standing for the machine; each task takes the slots its table measured and gets the matching DUE memory budget; a last task keeps the slots up to date (ADR-012).

```
due schedule export <target> [options]
```

| Argument | Required | Type | Description |
|---|---|---|---|
| `target` | yes | text | What to run: 'all', a source or 'source.stream'. |

| Option | Type | Default | Description |
|---|---|---|---|
| `--to` | text |  | github-actions \| airflow \| cloud-scheduler \| eventbridge **(required)** |
| `--cron` | text |  | Cron expression (UTC). **(required)** |
| `--project`, `-C` | path | `.` | Project directory. |
| `--profile`, `-p` | text |  | Profile to use. |
| `--output`, `-o` | path |  | Write here (default: print). |
| `--capacity` | text | `auto` | Airflow: 'auto' (detect) or memory=<size>,cpus=<n>. |
| `--project-path` | text |  | Airflow: the project's path where tasks run. |
| `--due-command` | text | `due` | Airflow: how tasks call DUE (e.g. /opt/due/venv/bin/due). |

## `schedule list`

List the schedules DUE created for this project.

```
due schedule list [options]
```

| Option | Type | Default | Description |
|---|---|---|---|
| `--project`, `-C` | path | `.` | Project directory. |
| `--profile`, `-p` | text |  | Profile to use. |

## `schedule remove`

Remove a schedule DUE created (nothing else is touched).

```
due schedule remove <target> [options]
```

| Argument | Required | Type | Description |
|---|---|---|---|
| `target` | yes | text | Target used with `due schedule add`. |

| Option | Type | Default | Description |
|---|---|---|---|
| `--project`, `-C` | path | `.` | Project directory. |
| `--profile`, `-p` | text |  | Profile to use. |

## `spec`

Spec reference: field tags (* mandatory / optional), JSON Schema.

## `spec fields`

List spec fields with their tag: * mandatory, * when … (conditional), or optional + default.

```
due spec fields [path] [options]
```

| Argument | Required | Type | Description |
|---|---|---|---|
| `path` | no | text | Field path prefix, e.g. 'source.auth', 'streams.*.incremental'. |

| Option | Type | Default | Description |
|---|---|---|---|
| `--kind`, `-k` | text |  | project \| source \| stream |
| `--mandatory`, `-m` | flag |  | Only mandatory and conditional fields. |
| `--format`, `-f` | text | `table` | table \| markdown |

## `spec schema`

JSON Schema for editor autocomplete/validation; `required` lists only truly mandatory fields.

```
due spec schema [options]
```

| Option | Type | Default | Description |
|---|---|---|---|
| `--kind`, `-k` | text | `source` | project \| source |
| `--output`, `-o` | path |  | Write to a file instead of stdout. |

## `state`

Show a stream's saved progress, or reset it so the next run starts from `incremental.start`.

```
due state <action> <selection> [options]
```

| Argument | Required | Type | Description |
|---|---|---|---|
| `action` | yes | text | show \| reset |
| `selection` | yes | text | Stream, as 'source.stream'. |

| Option | Type | Default | Description |
|---|---|---|---|
| `--project`, `-C` | path | `.` | Project directory. |
| `--profile`, `-p` | text |  | Profile to use. |
| `--partition` | text |  | Partition slug (default: all). |
| `--yes`, `-y` | flag |  | Do not ask for confirmation. |

## `test`

Record a stream's real responses (secrets redacted); replay them offline with assertions (CI).

```
due test <action> [selection] [options]
```

| Argument | Required | Type | Description |
|---|---|---|---|
| `action` | yes | text | record \| replay |
| `selection` | no | text | Stream as 'source.stream' (replay: default all cassettes). |

| Option | Type | Default | Description |
|---|---|---|---|
| `--project`, `-C` | path | `.` | Project directory. |
| `--profile`, `-p` | text |  | Profile to use. |
| `--pages` | integer |  | Pages to record (default: devx.cassette_pages). |

## `ui`

Local web UI: build sources without writing YAML, preview, run, schedule. Localhost only.

```
due ui [options]
```

| Option | Type | Default | Description |
|---|---|---|---|
| `--project`, `-C` | path | `.` | Project directory. |
| `--profile`, `-p` | text |  | Profile to use. |
| `--port` | integer |  | Port (default: ui.port, 8765). |
| `--host` | text |  | Loopback address to bind (default: ui.host, 127.0.0.1). |
| `--no-browser` | flag |  | Do not open a browser tab. |

## `unlock`

Force-release a stream's lock left by a crashed or killed run (ADR-006).

```
due unlock <selection> [options]
```

| Argument | Required | Type | Description |
|---|---|---|---|
| `selection` | yes | text | Stream whose lock to release, as 'source.stream'. |

| Option | Type | Default | Description |
|---|---|---|---|
| `--project`, `-C` | path | `.` | Project directory. |
| `--profile`, `-p` | text |  | Profile to use. |
| `--yes`, `-y` | flag |  | Do not ask for confirmation. |

## `validate`

Validate specs: schema, references, secrets syntax, templates and hooks.

```
due validate [target] [options]
```

| Argument | Required | Type | Description |
|---|---|---|---|
| `target` | no | path | Project directory, due_project.yaml, or a single source file. |

| Option | Type | Default | Description |
|---|---|---|---|
| `--project`, `-C` | path | `.` | Project directory. |
| `--profile`, `-p` | text |  | Profile to use. |
| `--check-secrets` | flag |  | Warn about ${ENV} references that are not set. |
| `--strict` | flag |  | Treat warnings as errors. |
| `--allow-literal-secrets` | flag |  | Accept literal values in secret fields. |
