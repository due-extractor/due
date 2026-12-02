# DUE Spec v1: Reference

<sub>DUE · by Abhishek Manjunatha</sub>

_**Final for 1.0** (spec_version 1): design frozen 2026-11-27, audited and finalised 2026-12-02 (DUE_PLAN.md §9, Change 10)._ Within 1.x, changes are additive only. A breaking change needs spec_version 2, a new major version and a `due migrate` step. Changes require a decisions-log entry in DUE_PLAN.md §9. This document is normative for the pydantic models. The JSON Schema `due-spec-v1.schema.json` is generated from them (ADR-001).

A **project** is a folder:
```
my-lake/
  due_project.yaml        # project settings, profiles, destination, alerts, defaults
  sources/
    github.yaml           # one file per source (this document, §2)
    usgs.yaml
  hooks/                  # optional Python hooks
    mycorp.py
  .env                    # optional, git-ignored, read for ${ENV}
```

## 0. Interpolation
| Syntax | Resolved | Use for | Example |
|---|---|---|---|
| `${NAME}` | once, at load | env vars and secrets (always redacted) | `${GITHUB_TOKEN}` |
| `${keyring:svc/name}` | at load | OS keyring (`due-extractor[keyring]`) | `${keyring:due/github}` |
| `${aws-sm:name#key}` / `${gcp-sm:projects/p/secrets/s}` / `${azure-kv:vault/name}` | at load | cloud secret managers | |
| `${NAME:-default}` | at load | env var with a default value | `${DUE_ENV:-dev}` |
| `{{ expr }}` | at runtime (sandboxed Jinja2) | windows, state, pages, parents, steps, matrix | `{{ window.start \| iso }}` |

**Runtime context available in `{{ }}`:**
- `window.start`, `window.end`, `window.id`
- `state.cursor`
- `partition` (the matrix value or values)
- `parent` (the parent record, in child streams)
- `steps.<name>` (the JSON of a step's response)
- `page.number`, `page.offset`, `page.cursor`
- `run.id`, `run.started_at`
- `var.<name>` (project vars)
- `now()`, `today()`
- `days(n)`, `hours(n)`, `minutes(n)`, for date arithmetic such as `today() - days(30)`

Templates are allowed in `request`, `params`, `headers`, `json`, `incremental.start` and `steps`.

**Filters:**
- `iso`, `epoch`, `epoch_ms`
- `date('%Y-%m-%d')`
- `urlencode`, `b64`
- `sha256` and `hmac_sha256(secret)`, for signed requests

---

## 0a. Field tags: mandatory `*`, optional, conditional (Change 7)
Every field in this spec carries one tag. The authoritative, always-current list is the generated **[field reference](SPEC_V1_FIELDS.md)**, which you can also browse with `due spec fields [path]`.

| Tag | Meaning |
|---|---|
| `*` **mandatory** | You must write it. No default exists (e.g. `source.name`, `source.base_url`). |
| optional | Has a built-in default from `defaults.yaml` (shown), or is off when omitted. |
| `*` **conditional** | Mandatory only in a context, e.g. `auth.token*` when `auth.type: bearer`, `incremental.cursor_field*` when `incremental` is set, `request*` when `type: rest`. |

The same catalog drives the editor JSON Schema (`due spec schema`), the UI's `*` markers and inline validation, and the comments in `due init` templates.

## 1. `due_project.yaml`

```yaml
spec_version: 1
name: my-lake
default_profile: dev

vars:                              # reusable values → {{ var.x }}
  org: acme

sources: "sources/*.yaml"          # glob or list

profiles:
  dev:
    destination:
      url: "file://./lake"         # file:// | s3:// | gs:// | abfs://
      format: ndjson
  prod:
    destination:
      url: "s3://acme-lake/raw"
      format: parquet
      compression: zstd
      storage_options: { profile: "data-prod" }   # passed to fsspec
    network: { proxy: "${HTTPS_PROXY}", ca_bundle: "./certs/corp.pem" }

destination:                       # defaults; profile and source/stream may override
  format: ndjson                   # ndjson | csv | parquet | avro
  compression: gzip                # none | gzip | zstd | snappy (parquet/avro)
  part_max_records: 100000
  part_max_bytes: 128MB
  supersede_order: gap_first       # gap_first | dup_first (ADR-002)

run:
  max_concurrency: 8
  lock: { mode: wait, ttl: 15m, wait_timeout: 10m }   # mode: wait | skip
  limits: { max_runtime: 2h }

retention: { keep_days: 90, keep_runs: null }

pii:
  detect: [email, phone, card, token, ip]   # built-in detectors
  default_action: hash                      # hash | mask | drop | allow
  salt: "${DUE_PII_SALT}"

alerts:
  branding: true                            # small "DUE · by Abhishek Manjunatha" footer
  channels:
    team_slack: { type: slack, webhook: "${SLACK_WEBHOOK}" }
    oncall:     { type: pagerduty, routing_key: "${PD_KEY}" }
    mail:       { type: email, smtp: { host: smtp.office365.com, port: 587, user: "${SMTP_USER}", password: "${SMTP_PASS}" }, to: ["data-team@example.com"] }
  rules:
    - on: [run.failed, integrity.failed, limit.exceeded]
      channels: [team_slack, oncall]
    - on: [integrity.warned, volume.collapsed, records.rejected, pii.detected]
      channels: [team_slack]
      throttle: 6h
    - on: [run.succeeded]
      channels: [mail]
      enabled: false

params:                            # declare ${NAME} placeholders (Change 7); optional block
  GITHUB_TOKEN:
    description: GitHub token with read access to the repos
    secret: true                   # value is never printed
    pattern: "^(ghp_|github_pat_)" # regex, matched against the raw value
  DUE_PII_SALT: { secret: true, min: 16 }          # min/max = length for strings
  REGION:       { required: false, default: eu, allowed: [eu, us] }
  PAGE_SIZE:    { type: integer, required: false, default: "100", min: 1, max: 1000 }
  # per param: type (string|integer|number|boolean|url|email|duration, default string),
  #            required (default true), default (only when required: false), secret (default false),
  #            pattern, allowed, min, max, description

observe:
  log_format: json                 # json | pretty
  report: true                     # HTML report per run → <root>/_due/runs/<run_id>.html
  otel: { enabled: false, endpoint: "http://localhost:4317" }
  openlineage: { enabled: false, url: "${OPENLINEAGE_URL}" }
```

---

## 2. Source file (`sources/<name>.yaml`)

```yaml
spec_version: 1
source:
  name: github                     # [a-z0-9_]+ ; becomes a lake folder
  description: GitHub REST API
  base_url: https://api.github.com
  headers: { Accept: application/vnd.github+json, User-Agent: due }
  auth: …                          # §2.1
  rate_limit: …                    # §2.2
  retry: …                         # §2.3
  network: …                       # §2.4
  limits: …                        # §2.5
  destination: { format: parquet } # optional override

defaults:                          # merged into every stream
  primary_key: id

streams:
  <stream_name>: …                 # §3
```

### 2.1 `auth`
```yaml
auth: { type: none }
auth: { type: api_key, in: header, name: X-API-Key, value: "${KEY}" }    # in: header | query
auth: { type: bearer, token: "${TOKEN}" }
auth: { type: basic, username: "${U}", password: "${P}" }
auth: { type: oauth2_client_credentials, token_url: https://…/token,
        client_id: "${ID}", client_secret: "${SECRET}", scopes: [read], audience: null }
auth:                              # request chaining
  type: chain
  steps:
    login:
      request: { method: POST, path: /auth/login, json: { user: "${U}", pass: "${P}" } }
  apply: { header: Authorization, value: "Bearer {{ steps.login.access_token }}" }
  ttl: 50m
  refresh_on: [401]
auth: { type: hook, hook: "hooks.mycorp:sign" }   # async def sign(request, ctx) -> request
```

**Optional credentials (clarification C2):** for `api_key` and `bearer`, a value that resolves to an empty string, e.g. `${GITHUB_TOKEN:-}`, sends no credential at all. That makes public-or-authenticated APIs work without separate specs.

### 2.2 `rate_limit`
```yaml
rate_limit:
  requests_per_second: 5           # token bucket
  burst: 10
  max_concurrency: 4               # per host
  adaptive: true                   # obey Retry-After, X-RateLimit-Remaining/Reset, body `backoff`
  backoff_field: backoff           # JMESPath into the body (e.g. Stack Exchange)
```

### 2.3 `retry`
```yaml
retry:
  max_attempts: 5                  # request layer
  backoff: { initial: 1s, max: 60s, multiplier: 2, jitter: full }
  retry_on: [timeout, connect, 408, 429, 500, 502, 503, 504]
  circuit_breaker: { failures: 10, cooldown: 2m }
  stream_attempts: 2               # stream layer
  on_poison_page: fail             # fail | skip: a page that still fails to decode after 3 fetches
                                   # skip = raw page to _rejected/ + page.poisoned alert, then carry on
                                   # (none / page_number / offset_limit / time_window paging only)
  timeout: { connect: 10s, read: 60s }
```

### 2.4 `network`
```yaml
network:
  proxy: "${HTTPS_PROXY}"          # also honours HTTP(S)_PROXY / NO_PROXY env
  ca_bundle: ./certs/corp.pem
  client_cert: { cert: ./certs/me.crt, key: ./certs/me.key, password: "${KEY_PASS}" }
  verify: true                     # false requires explicit setting and logs a warning
  http2: true
```

### 2.5 `limits` (safety)
```yaml
limits: { max_requests: 10000, max_pages: 2000, max_records: 5000000, max_runtime: 30m }
```

---

## 3. Stream

```yaml
streams:
  issues:
    type: rest                     # rest | graphql | soap | file | report
    request:
      method: GET
      path: /repos/{{ partition.repo }}/issues
      params: { state: all, per_page: 100, sort: updated, direction: asc }
      headers: {}
      json: null                   # body for POST
      conditional: etag            # etag | last_modified | none
    decode: { format: json }       # §3.3
    records: "$"                   # §3.4
    paginate: { type: link_header }   # §3.2
    primary_key: [id]              # string or list (composite)
    incremental:                   # §3.5 (omit = full refresh)
      cursor_field: updated_at
      cursor_type: iso8601         # iso8601 | epoch | epoch_ms | int | date
      param: since                 # request param to send window.start (optional)
      param_format: iso            # iso | epoch | date('%Y-%m-%d')
      end_param: null              # if the API accepts an upper bound
      start: 2024-01-01T00:00:00Z  # first-run start
      lookback: 1h
      safety_lag: 1m
      window_size: null            # e.g. 1d → split long ranges into daily windows (time_window)
    # full_refresh: { grain: day } # instead of incremental: day | hour | run
    deletes: { mode: snapshot_diff, every: 7d }   # optional
    matrix: { repo: [python/cpython, pandas-dev/pandas] }   # §3.6
    pii: { fields: { user.email: hash, body: allow } }   # §3.7
    integrity: …                   # §3.8
    destination: { format: parquet }
    limits: { max_pages: 500 }
```

**Records land exactly as the API returned them** (DUE is EL, not ETL). The only changes are PII protection, when configured, and the added `_due_*` metadata columns (§4). There's no transform, schema or data-quality section; those belong downstream.

**Field references:** `primary_key`, `incremental.cursor_field`, `parent.key` and `pii.fields` are paths into the record as the API returned it, in dotted form such as `properties.updated`. `due validate` checks them against a preview.

### 3.1 Stream `type`s
| type | Extra keys |
|---|---|
| `rest` | `request` |
| `graphql` | `graphql: { endpoint: /graphql, query: "…", variables: {…} }` + `paginate: {type: cursor, cursor_path: data.x.pageInfo.endCursor, has_more_path: data.x.pageInfo.hasNextPage, variable: after}` |
| `soap` | `soap: { endpoint: /svc.asmx, action: "http://tempuri.org/Add", version: "1.1", envelope: "<soap:Envelope …>{{ … }}</soap:Envelope>" }`, `records` as XPath, `namespaces: {…}` |
| `file` | `request` pointing at the file; `decode: { format: csv, archive: zip, member: "*.csv" }` |
| `report` | `steps: { create: {request…, extract: {id: id}}, poll: {request…, until: "status == 'DONE'", interval: 10s, timeout: 30m, fail_if: "status == 'FAILED'"}, download: {request: {url: "{{ steps.poll.url }}"}} }` |
| child (any type) | `parent: { stream: stories, key: id, max_concurrency: 10, mode: separate }`, with `{{ parent.id }}` in the request |

Report poll conditions (`until`, `fail_if`) test the status response. A field missing from it is undefined, not an error: it is false and unequal to anything, and `field is defined` tests for it. That matters when a status call redirects to the results once the job is done (UniProt's ID-mapping API does), so the last body has a different shape: `until: "jobStatus == 'FINISHED' or results is defined"`.

### 3.2 `paginate`
| type | Keys | Stops when |
|---|---|---|
| `none` | — | after the first response |
| `page_number` | `param: page`, `size_param: per_page`, `size: 100`, `start: 1`, `total_pages_path` | an empty page, fewer records than `size`, or `page > total_pages` |
| `offset_limit` | `offset_param: offset`, `limit_param: limit`, `limit: 100`, `start: 0` (use `1` for 1-based APIs), `total_path: total` | an empty page, or `offset ≥ total` |
| `cursor` | `cursor_path: next_cursor`, `param: cursor`, `has_more_path` (optional), `in: query \| body \| variables` | the cursor is null or empty, or `has_more` is false |
| `next_url` | `next_path: next` (JMESPath) | `next` is null or empty |
| `link_header` | `rel: next` | no `rel="next"` |
| `time_window` | `window_size: 1d` (uses `incremental.param`/`end_param`) | the window range is exhausted; can be combined with an inner paginator through `inner: {type: …}` |
| `hook` | `hook: "hooks.x:next_request"` | the hook returns `None` |

**A repeated cursor, URL or page is always detected and stops the stream with an error,** so a stream can never loop forever (legacy D2).

### 3.3 `decode`
`format`:
- `json` and `ndjson`
- `xml`, with `namespaces`
- `csv`, with `delimiter`, `header`, `encoding` and `quotechar`
- `tsv`
- `excel`, with `sheet` and `header_row`
- `parquet`
- `avro` (clarification C3; requires the `avro` extra)
- `text`, with `line_regex`
- `auto`, the default: decided from the Content-Type header and file extension

`archive`: `zip` or `gzip` (auto-detected), plus `member: "<glob>"`.

`hook`: `decode: { format: hook, hook: "hooks.x:parse" }` for proprietary payloads, using `def parse(body, ctx) -> Iterable[dict]`. Hooks exist only for **reading** an API (auth, paginate, parse), never for transforming records.

### 3.4 `records` selector
- JSON uses JMESPath: `data.items`, `features`, `query.recentchanges`.
- XML uses XPath: `//Cube/Cube/Cube`, `//ns:Item`.
- `"$"` means the whole body. A bare array is accepted as-is, and a single object becomes one record.
- **Scalar records,** such as an array of IDs `[1, 2, 3]`, are wrapped as `{"value": <scalar>}`. You can rename the field with `scalar_field: id`.
- **XML elements become records:**
  - attributes become fields, without the `@`
  - leaf child elements become fields named after their tag
  - repeated children become arrays
  - `decode.xml.inherit_attributes: [time]` copies attributes from ancestor elements, for example the ECB `time` attribute on a parent `Cube`
- If `records` is omitted, auto-detection tries `data`, `results`, `items`, `records`, `list` and `value`, and `due doctor` reports what it chose.

### 3.5 `incremental`
See the comments above. The window semantics are in ADR-002.

If `param` is omitted, the API is fetched in full and filtered client-side by `cursor_field`. `doctor` warns about the cost.

### 3.6 `matrix`
Each matrix value becomes a **partition**, with its own state, windows and `p=<slug>` folder. Several keys produce their cartesian product.

You can also use `matrix_from: { stream: accounts, field: id }` to build partitions from another stream's latest data.

### 3.7 `pii`
```yaml
pii:
  fields: { user.email: hash, phone: mask, ssn: drop, body: allow }   # explicit, wins over detection
  detect: inherit            # inherit project pii.detect | [email, phone, card, token, ip] | none
```
Actions:
- `hash`: salted SHA-256, so joins still work
- `mask`: keeps the last 4 characters
- `drop`: removes the field
- `allow`

A detected but unconfigured PII field gets the project's `default_action` and raises a `pii.detected` event, so you can make the choice explicit.

### 3.8 `integrity`: extraction completeness only
These checks answer *"did DUE get everything the API had?"*. They are **not** business data-quality rules.
```yaml
integrity:
  reconcile_total:    { path: total_count, tolerance: 0, action: fail }   # compare fetched count with the API's own total
  min_records:        { value: 1, action: fail }                          # empty-result guard (silent 200 [])
  volume_collapse:    { lookback_runs: 7, min_ratio: 0.2, action: warn }  # count < 20% of median of recent runs
  max_rejected_ratio: { value: 0.01, action: fail }                       # unparseable / keyless records
```
**Always on, nothing to configure:**
- pagination integrity: repeated pages, cursors or URLs stop the stream (§3.2)
- the `primary_key` and `cursor_field` must exist in each record; otherwise the record goes to `_rejected/` with the reason
- records that can't be parsed go to `_rejected/`

**Defaults** come from `defaults.yaml` (ADR-011):
- `reconcile_total` is on whenever the paginator defines `total_path` (or `total_pages_path`).
- `min_records` is on for full-refresh streams and off for incremental streams, where an empty window is normal.
- `volume_collapse` is on for full-refresh streams, as a warning.
- `max_rejected_ratio` is 0.01, as a failure.

**`action: fail` blocks the commit.** The previous data stays current and an `integrity.failed` alert fires. `warn` commits and fires `integrity.warned`, or `volume.collapsed` for that check.

The manifest also lists the **observed fields** (paths and JSON types). This is information for downstream tools, and DUE takes no action on it.

---

## 4. Metadata columns (always added)
| Column | Meaning |
|---|---|
| `_due_source`, `_due_stream` | origin |
| `_due_partition` | matrix partition slug, or null |
| `_due_window` | window id |
| `_due_run_id`, `_due_attempt_id` | lineage |
| `_due_extracted_at` | UTC timestamp when the record was received |
| `_due_cursor` | the record's cursor value, normalised (UTC timestamp or int); null for full-refresh streams. Used by the `latest` view |
| `_due_op` | `insert` \| `update` \| `delete` |
| `_due_hash` | SHA-256 of the canonical payload (after PII) |

You can rename the prefix with `destination.metadata_prefix` (default `_due_`).

---

## 4a. Placeholder declarations: `params` (Change 7)
- **Names** use environment-variable style (`^[A-Za-z_][A-Za-z0-9_]*$`) and match `${NAME}` references in any project or source file.
- **Declarations are checked by `due validate`:**
  - a `required` param cannot have a default
  - `pattern` must compile
  - a `default` must satisfy its own rules
  - `allowed` values must fit the type
- **Once `params` is non-empty,** `due validate` warns about `${NAME}` references that aren't declared, and about declared params nobody uses. `--strict` turns these into errors.
- **`due validate --check-secrets`** checks each value from the environment or `.env` against its declaration:
  - required params are set
  - the type converts
  - the pattern matches
  - the value is in `allowed`
  - it is within `min`/`max` (the value for numbers, the length for strings)

  For `secret: true` params, messages never include the value.
- **At runtime,** a param's `default` is used when the variable isn't set and the reference has no inline `${NAME:-x}` default. Inline defaults win, and `due validate` warns if both are given.
- **Only environment-style references** (`${NAME}`) are declared. Provider references (`${keyring:…}`, `${aws-sm:…}` and so on) are resolved by their provider.

## 5. Validation rules (enforced by `due validate`)
- Source, stream, profile and channel names are `^[a-z][a-z0-9_]{0,62}$` (they become lake paths or keys). The project `name` may also contain hyphens (clarification C1). Stream names are unique within a source.
- Secrets are only accepted as `${…}` references. A literal value in a field marked secret (`token`, `password`, `client_secret`, `webhook`, `routing_key`) is an error, unless `--allow-literal-secrets` is passed.
- `incremental` needs `cursor_field`. `deletes.snapshot_diff` needs `primary_key`.
- `report` streams need `steps.create` and `steps.poll` or `steps.download`.
- Unknown keys are an error, with a "did you mean…?" suggestion.
