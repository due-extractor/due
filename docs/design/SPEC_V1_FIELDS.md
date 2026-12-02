# DUE Spec v1: field reference (generated)

<sub>DUE · by Abhishek Manjunatha</sub>

> Generated from the models and `defaults.yaml` (`python tools/gen_field_reference.py`).
> **Do not edit by hand.** Browse interactively with `due spec fields [path]`.
> Legend: `*` mandatory · `* when …` / `* for each …` conditional (mandatory in that context) ·
> optional (default shown). Fields under a map or list (e.g. `alerts.rules[]`) apply to each entry.
> Secret fields only accept `${…}` references.

## Project file (`due_project.yaml`)

92 fields · 2 mandatory

| Field | Req | Type | Default | Rules | Description |
|---|---|---|---|---|---|
| `spec_version` | **\*** | one of |  | 1 | Spec format version. |
| `name` | **\*** | string |  | pattern ^[a-z][a-z0-9_-]{0,62}$ | Project name (lowercase, digits, underscores, hyphens). |
| `default_profile` | optional | string | dev | pattern ^[a-z][a-z0-9_]{0,62}$ | Profile used when none is given (--profile or DUE_PROFILE). |
| `vars` | optional | mapping → any | {} |  | Reusable values, available as `{{ var.<name> }}`. |
| `params` | optional | mapping → block | {} |  | Declarations of `${NAME}` placeholders: required/optional, type and validation. |
| `params.<name>.type` | optional | one of | string | string \| integer \| number \| boolean \| url \| email \| duration | Expected value type. |
| `params.<name>.required` | optional | boolean | true |  | The variable must be set (no default). |
| `params.<name>.default` | optional | string or integer or number or boolean or any | null (off) |  | Value used when the variable is not set (only when required is false). |
| `params.<name>.secret` | optional | boolean | false |  | The value is sensitive: never printed in messages, logs or reports. |
| `params.<name>.pattern` | optional | string | null (off) |  | Regex the raw value must match (Python syntax, searched from the start). |
| `params.<name>.allowed` | optional | list of string or integer or number or boolean | null (off) |  | The value must be one of these. |
| `params.<name>.min` | optional | number | null (off) |  | Minimum: the number for integer/number, the length for other types. |
| `params.<name>.max` | optional | number | null (off) |  | Maximum: the number for integer/number, the length for other types. |
| `params.<name>.description` | optional | string | null (off) |  | What the placeholder is for (shown in docs, the UI and error messages). |
| `sources` | optional | string or list of string | sources/*.yaml |  | Glob(s) of source files, relative to the project folder. |
| `profiles` | optional | mapping → mapping → any | {} |  | Named overlays of project settings (e.g. dev, prod). |
| `destination` | optional | block | (block) |  | Default lake destination for every stream. |
| `destination.url` | optional | string | file://./lake |  | Lake root: file://, s3://, gs://, abfs:// or memory://. |
| `destination.format` | optional | one of | ndjson | ndjson \| csv \| parquet \| avro | Output file format. |
| `destination.compression` | optional | one of | gzip | none \| gzip \| zstd \| snappy | File compression (snappy only for parquet/avro). |
| `destination.part_max_records` | optional | integer | 100000 | >= 1 | Roll over to a new part file after this many records. |
| `destination.part_max_bytes` | optional | size | 128MB |  | Roll over to a new part file after this many bytes (before compression). |
| `destination.supersede_order` | optional | one of | gap_first | gap_first \| dup_first | Rerun swap order for file-listing readers: brief gap (default) or brief duplicates. |
| `destination.metadata_prefix` | optional | string | _due_ | min length 1 | Prefix of the metadata columns added to every record. |
| `destination.storage_options` | optional | mapping → any | {} |  | Options passed to the storage backend (e.g. AWS profile, endpoint). |
| `run` | optional | block | (block) |  | Run-wide concurrency, locking and limits. |
| `run.max_concurrency` | optional | integer | 8 | >= 1 | Most streams and partitions run in parallel; fewer when memory or CPU would not fit (ADR-012). |
| `run.lock` | optional | block | (block) |  | Overlap protection between runs. |
| `run.lock.mode` | optional | one of | wait | wait \| skip | When a stream is already running: wait for it, or skip this run. |
| `run.lock.ttl` | optional | duration | 15m |  | Lease length; renewed while running, taken over when expired. |
| `run.lock.wait_timeout` | optional | duration | 10m |  | Maximum wait in wait mode. |
| `run.limits` | optional | block | (block) |  | Run-wide safety limits. |
| `run.limits.max_runtime` | optional | duration | null (off) |  | Stop the whole run cleanly after this long. |
| `retention` | optional | block | (block) |  | How long superseded and old runs are kept. |
| `retention.keep_days` | optional | integer | null (off) | >= 1 | Delete superseded and expired runs older than this (due prune). |
| `retention.keep_runs` | optional | integer | null (off) | >= 1 | Keep at most this many runs per window. |
| `pii` | optional | block | (block) |  | Project-wide PII detection and default action. |
| `pii.detect` | optional | list of one of | ["email", "phone", "card", "token"] | items: email \| phone \| card \| token \| ip | Detectors applied to every stream unless the stream overrides them. |
| `pii.default_action` | optional | one of | hash | hash \| mask \| drop \| allow | Action for detected fields without an explicit rule. |
| `pii.salt` | optional | string | null (off) | ${…} reference | Salt for hashing, as a `${…}` reference (keeps hashes stable but unguessable). 🔒 |
| `alerts` | optional | block | (block) |  | Notification channels and rules. |
| `alerts.branding` | optional | boolean | true |  | Show the small 'DUE · by Abhishek Manjunatha' footer in alerts. |
| `alerts.channels` | optional | mapping → block (by type) | {} |  | Named notification channels. |
| `alerts.channels.<name>.type` | **\*** for each channels entry | one of |  | slack \| teams \| gchat \| discord \| pagerduty \| webhook \| email | Selects the channels variant; each variant has its own fields below. |
| `alerts.channels.<name>[slack].webhook` | **\*** for each channels entry and when channels.type: slack | string |  | ${…} reference | Webhook URL, as a `${…}` reference. 🔒 |
| `alerts.channels.<name>[slack].channel` | optional | string | null (off) |  | Channel override, if the webhook allows it. |
| `alerts.channels.<name>[teams].webhook` | **\*** for each channels entry and when channels.type: teams | string |  | ${…} reference | Webhook URL, as a `${…}` reference. 🔒 |
| `alerts.channels.<name>[gchat].webhook` | **\*** for each channels entry and when channels.type: gchat | string |  | ${…} reference | Webhook URL, as a `${…}` reference. 🔒 |
| `alerts.channels.<name>[discord].webhook` | **\*** for each channels entry and when channels.type: discord | string |  | ${…} reference | Webhook URL, as a `${…}` reference. 🔒 |
| `alerts.channels.<name>[pagerduty].routing_key` | **\*** for each channels entry and when channels.type: pagerduty | string |  | ${…} reference | Integration routing key, as a `${…}` reference. 🔒 |
| `alerts.channels.<name>[webhook].url` | **\*** for each channels entry and when channels.type: webhook | string |  | ${…} reference | Target URL, as a `${…}` reference (URLs often embed tokens). 🔒 |
| `alerts.channels.<name>[webhook].headers` | optional | mapping → string | null (off) |  | Extra headers. |
| `alerts.channels.<name>[email].smtp` | **\*** for each channels entry and when channels.type: email | block |  |  | SMTP server settings. |
| `alerts.channels.<name>[email].smtp.host` | **\*** for each channels entry and when channels.type: email | string |  |  | SMTP server host. |
| `alerts.channels.<name>[email].smtp.port` | **\*** for each channels entry and when channels.type: email | integer |  | >= 1 | SMTP server port. |
| `alerts.channels.<name>[email].smtp.user` | optional | string | null (off) |  | SMTP user name. |
| `alerts.channels.<name>[email].smtp.password` | optional | string | null (off) | ${…} reference | SMTP password, as a `${…}` reference. 🔒 |
| `alerts.channels.<name>[email].smtp.starttls` | optional | boolean | null (off) |  | Upgrade the connection with STARTTLS. |
| `alerts.channels.<name>[email].to` | **\*** for each channels entry and when channels.type: email | list of string |  | min 1 item(s) | Recipients. |
| `alerts.channels.<name>[email].from` | optional | string | null (off) |  | Sender address. |
| `alerts.rules` | optional | list of block | [] |  | Which events go to which channels. |
| `alerts.rules[].on` | **\*** for each rules entry | list of string |  | min 1 item(s) | Events that trigger this rule. |
| `alerts.rules[].channels` | **\*** for each rules entry | list of string |  | min 1 item(s) | Channel names (from alerts.channels) to notify. |
| `alerts.rules[].throttle` | optional | duration | null (off) |  | Send at most one identical alert per this period. |
| `alerts.rules[].enabled` | optional | boolean | null (off) |  | Set false to keep the rule but switch it off. |
| `observe` | optional | block | (block) |  | Logs, reports, metrics and lineage. |
| `observe.log_format` | optional | one of | pretty | pretty \| json | Console logs for humans (pretty) or machines (json). |
| `observe.report` | optional | boolean | true |  | Write an HTML report for every run. |
| `observe.otel` | optional | block | (block) |  | OpenTelemetry metrics. |
| `observe.otel.enabled` | optional | boolean | false |  | Export run metrics via OpenTelemetry (extra: otel). |
| `observe.otel.endpoint` | optional | string | null (off) |  | OTLP endpoint. |
| `observe.openlineage` | optional | block | (block) |  | OpenLineage events. |
| `observe.openlineage.enabled` | optional | boolean | false |  | Emit OpenLineage run events. |
| `observe.openlineage.url` | optional | string | null (off) |  | OpenLineage endpoint. |
| `network` | optional | block | (block) |  | Default network settings for every source. |
| `network.proxy` | optional | string | null (off) |  | HTTP(S) proxy URL; HTTP(S)_PROXY / NO_PROXY environment variables are also honoured. |
| `network.ca_bundle` | optional | string | null (off) |  | Path to a custom CA bundle (corporate TLS inspection). |
| `network.client_cert` | optional | block | null (off) |  | mTLS client certificate. |
| `network.client_cert.cert` | **\*** when client_cert is set | string |  |  | Path to the client certificate (PEM). |
| `network.client_cert.key` | **\*** when client_cert is set | string |  |  | Path to the client private key (PEM). |
| `network.client_cert.password` | optional | string | null (off) | ${…} reference | Key password, as a `${…}` reference. 🔒 |
| `network.verify` | optional | boolean | true |  | Verify TLS certificates; false logs a warning on every run. |
| `network.http2` | optional | boolean | true |  | Use HTTP/2 when the server offers it. |
| `engine` | optional | block | (block) |  | Engine memory and buffer tuning. |
| `engine.memory` | optional | string | auto |  | Process memory budget: `auto` (container limit, else 512MB) or a size like `1GB`. |
| `engine.dedup_memory_records` | optional | integer or auto | auto |  | Keys kept in memory for deduplication before spilling to disk (`auto`: from the budget). |
| `engine.keyindex_memory_rows` | optional | integer or auto | auto |  | Lookback-index rows kept in memory before spilling to disk (`auto`: from the budget). |
| `engine.keyindex_max_rows` | optional | integer | 20000000 | >= 1 | Warn above this lookback-index size (consider a smaller lookback). |
| `engine.parquet_row_group_bytes` | optional | size or auto | auto |  | Parquet row group in uncompressed Arrow bytes (`auto`: from the budget; at least one batch). |
| `ui` | optional | block | (block) |  | Local web UI settings. |
| `ui.host` | optional | string | 127.0.0.1 |  | Address the local UI binds to (keep it on localhost). |
| `ui.port` | optional | integer | 8765 | >= 1; <= 65535 | Port of the local UI. |

## Source file (`sources/<name>.yaml`)

74 fields · 4 mandatory

| Field | Req | Type | Default | Rules | Description |
|---|---|---|---|---|---|
| `spec_version` | **\*** | integer |  | 1 | Spec format version. |
| `source.name` | **\*** | string |  | pattern ^[a-z][a-z0-9_]{0,62}$ | Source name; becomes a lake folder (lowercase, digits, underscores). |
| `source.description` | optional | string | null (off) |  | Free text shown in docs, the UI and reports. |
| `source.base_url` | **\*** | string |  |  | API base URL (http:// or https://). |
| `source.headers` | optional | mapping → string | {} |  | Headers sent with every request. |
| `source.auth` | optional | block (by type) | (block) |  | Authentication. |
| `source.auth.type` | optional | one of | none | none \| api_key \| bearer \| basic \| oauth2_client_credentials \| chain \| hook | Selects the auth variant; each variant has its own fields below. |
| `source.auth[api_key].in` | optional | one of | header | header \| query | Where the key is sent. |
| `source.auth[api_key].name` | optional | string | X-API-Key |  | Header or query-parameter name. |
| `source.auth[api_key].value` | **\*** when auth.type: api_key | string |  | ${…} reference | The key, as a `${…}` reference. 🔒 |
| `source.auth[bearer].token` | **\*** when auth.type: bearer | string |  | ${…} reference | The token, as a `${…}` reference. 🔒 |
| `source.auth[basic].username` | **\*** when auth.type: basic | string |  |  | User name. |
| `source.auth[basic].password` | **\*** when auth.type: basic | string |  | ${…} reference | Password, as a `${…}` reference. 🔒 |
| `source.auth[oauth2_client_credentials].token_url` | **\*** when auth.type: oauth2_client_credentials | string |  |  | Token endpoint URL. |
| `source.auth[oauth2_client_credentials].client_id` | **\*** when auth.type: oauth2_client_credentials | string |  |  | OAuth2 client id. |
| `source.auth[oauth2_client_credentials].client_secret` | **\*** when auth.type: oauth2_client_credentials | string |  | ${…} reference | OAuth2 client secret, as a `${…}` reference. 🔒 |
| `source.auth[oauth2_client_credentials].scopes` | optional | list of string | [] |  | Requested scopes. |
| `source.auth[oauth2_client_credentials].audience` | optional | string | null (off) |  | Audience parameter, for providers that require one. |
| `source.auth[chain].steps` | **\*** when auth.type: chain | mapping → block |  | min 1 item(s) | Ordered steps; outputs are available as `{{ steps.<name>.… }}`. |
| `source.auth[chain].steps.<name>.request` | **\*** when auth.type: chain and for each steps entry | block |  |  | The request of this step (e.g. a login call). |
| `source.auth[chain].steps.<name>.request.method` | optional | one of | GET | GET \| POST \| PUT \| PATCH | HTTP method. |
| `source.auth[chain].steps.<name>.request.path` | optional | string | "" |  | Path appended to `source.base_url`; may contain `{{ … }}` expressions. |
| `source.auth[chain].steps.<name>.request.url` | optional | string | null (off) |  | Absolute URL that replaces base_url + path (e.g. a download link from a previous step). |
| `source.auth[chain].steps.<name>.request.params` | optional | mapping → any | {} |  | Query parameters; values may contain `{{ … }}` expressions. |
| `source.auth[chain].steps.<name>.request.headers` | optional | mapping → string | {} |  | Extra headers for this request (merged over `source.headers`). |
| `source.auth[chain].steps.<name>.request.json` | optional | any | null (off) |  | JSON request body (for POST/PUT/PATCH). |
| `source.auth[chain].steps.<name>.request.conditional` | optional | one of | none | none \| etag \| last_modified | Conditional requests to skip unchanged resources (HTTP 304). |
| `source.auth[chain].steps.<name>.extract` | optional | mapping → string | null (off) |  | Values to pick from the response (name → JMESPath) for later steps. |
| `source.auth[chain].apply` | **\*** when auth.type: chain | block |  |  | How the obtained token is applied to every request. |
| `source.auth[chain].apply.header` | **\*** when auth.type: chain | string |  |  | Header name to set on every request. |
| `source.auth[chain].apply.value` | **\*** when auth.type: chain | string |  |  | Header value; usually an expression such as `Bearer {{ steps.login.token }}`. |
| `source.auth[chain].ttl` | optional | duration | null (off) |  | Re-run the chain after this long; null = only on refresh_on statuses. |
| `source.auth[chain].refresh_on` | optional | list of integer | [401] |  | Statuses that trigger one re-authentication and a retry. |
| `source.auth[hook].hook` | **\*** when auth.type: hook | string |  | module.path:function | `module.path:function` receiving (request, ctx) and returning the request. |
| `source.rate_limit` | optional | block | (block) |  | Request rate and concurrency limits. |
| `source.rate_limit.requests_per_second` | optional | number | null (off) | > 0 | Token-bucket rate; null = unlimited (adaptive limits still apply). |
| `source.rate_limit.burst` | optional | integer | null (off) | >= 1 | Token-bucket burst size; null = half the rate (at least 1), which leaves the API some margin. |
| `source.rate_limit.max_concurrency` | optional | integer | 4 | >= 1 | Maximum parallel requests to this host. |
| `source.rate_limit.adaptive` | optional | boolean | true |  | Obey Retry-After, X-RateLimit-* headers and a body backoff field. |
| `source.rate_limit.backoff_field` | optional | string | null (off) |  | JMESPath to a 'wait N seconds' field in the response body (e.g. Stack Exchange `backoff`). |
| `source.rate_limit.scope` | optional | one of | machine | machine \| process | `machine`: one limit per API host for every DUE process here (parallel tasks); `process`: per run. |
| `source.retry` | optional | block | (block) |  | Retries, timeouts and circuit breaker. |
| `source.retry.max_attempts` | optional | integer | 5 | >= 1 | Attempts per request, including the first try. |
| `source.retry.backoff` | optional | block | (block) |  | Wait strategy between attempts. |
| `source.retry.backoff.initial` | optional | duration | 1s |  | Wait before the first retry. |
| `source.retry.backoff.max` | optional | duration | 60s |  | Upper bound for any single wait. |
| `source.retry.backoff.multiplier` | optional | number | 2 | >= 1 | Growth factor between retries. |
| `source.retry.backoff.jitter` | optional | one of | full | full \| equal \| none | Randomisation of waits, to avoid thundering herds. |
| `source.retry.retry_on` | optional | list of integer or timeout or connect | ["timeout", "connect", 408, 429, 500, 502, 503, 504] |  | HTTP statuses and error kinds that are retried. |
| `source.retry.circuit_breaker` | optional | block | (block) |  | Fail-fast protection for a failing host. |
| `source.retry.circuit_breaker.failures` | optional | integer | 10 | >= 1 | Consecutive failures per host before requests fail fast. |
| `source.retry.circuit_breaker.cooldown` | optional | duration | 2m |  | How long the circuit stays open before one trial request. |
| `source.retry.stream_attempts` | optional | integer | 2 | >= 1 | Whole-stream attempts after request retries are exhausted. |
| `source.retry.on_poison_page` | optional | one of | fail | fail \| skip | A page that keeps failing: fail the stream, or skip it to `_rejected/` with an alert. |
| `source.retry.timeout` | optional | block | (block) |  | Network timeouts. |
| `source.retry.timeout.connect` | optional | duration | 10s |  | TCP/TLS connect timeout. |
| `source.retry.timeout.read` | optional | duration | 60s |  | Timeout waiting for response data. |
| `source.network` | optional | block | (block) |  | Proxy, custom CA, mTLS and TLS settings (inherits from the project). |
| `source.network.proxy` | optional | string | null (off) |  | HTTP(S) proxy URL; HTTP(S)_PROXY / NO_PROXY environment variables are also honoured. |
| `source.network.ca_bundle` | optional | string | null (off) |  | Path to a custom CA bundle (corporate TLS inspection). |
| `source.network.client_cert` | optional | block | null (off) |  | mTLS client certificate. |
| `source.network.client_cert.cert` | **\*** when client_cert is set | string |  |  | Path to the client certificate (PEM). |
| `source.network.client_cert.key` | **\*** when client_cert is set | string |  |  | Path to the client private key (PEM). |
| `source.network.client_cert.password` | optional | string | null (off) | ${…} reference | Key password, as a `${…}` reference. 🔒 |
| `source.network.verify` | optional | boolean | true |  | Verify TLS certificates; false logs a warning on every run. |
| `source.network.http2` | optional | boolean | true |  | Use HTTP/2 when the server offers it. |
| `source.limits` | optional | block | (block) |  | Safety limits for every stream of this source. |
| `source.limits.max_requests` | optional | integer | null (off) | >= 1 | Stop cleanly (no commit) after this many requests. |
| `source.limits.max_pages` | optional | integer | null (off) | >= 1 | Stop cleanly after this many pages. |
| `source.limits.max_records` | optional | integer | null (off) | >= 1 | Stop cleanly after this many records. |
| `source.limits.max_runtime` | optional | duration | null (off) |  | Stop cleanly after this long. |
| `source.destination` | optional | mapping → any | {} |  | Destination overrides for every stream of this source. |
| `defaults` | optional | block | null (off) |  | Stream settings shared by every stream of this source. |
| `streams` | **\*** | mapping |  |  | Datasets extracted from this source (at least one). |

## Stream (`streams.<name>` in a source file)

169 fields · 0 mandatory

| Field | Req | Type | Default | Rules | Description |
|---|---|---|---|---|---|
| `streams.<name>.type` | optional | one of | rest | rest \| graphql \| soap \| file \| report | Kind of API call. |
| `streams.<name>.description` | optional | string | null (off) |  | Free text shown in docs, the UI and reports. |
| `streams.<name>.request` | **\*** when type is rest or file | block | null (off) |  | The HTTP request (rest and file streams). |
| `streams.<name>.request.method` | optional | one of | GET | GET \| POST \| PUT \| PATCH | HTTP method. |
| `streams.<name>.request.path` | optional | string | "" |  | Path appended to `source.base_url`; may contain `{{ … }}` expressions. |
| `streams.<name>.request.url` | optional | string | null (off) |  | Absolute URL that replaces base_url + path (e.g. a download link from a previous step). |
| `streams.<name>.request.params` | optional | mapping → any | {} |  | Query parameters; values may contain `{{ … }}` expressions. |
| `streams.<name>.request.headers` | optional | mapping → string | {} |  | Extra headers for this request (merged over `source.headers`). |
| `streams.<name>.request.json` | optional | any | null (off) |  | JSON request body (for POST/PUT/PATCH). |
| `streams.<name>.request.conditional` | optional | one of | none | none \| etag \| last_modified | Conditional requests to skip unchanged resources (HTTP 304). |
| `streams.<name>.graphql` | **\*** when type: graphql | block | null (off) |  | GraphQL settings (graphql streams). |
| `streams.<name>.graphql.endpoint` | **\*** when type: graphql | string |  |  | GraphQL endpoint path. |
| `streams.<name>.graphql.query` | **\*** when type: graphql | string |  |  | GraphQL query text. |
| `streams.<name>.graphql.variables` | optional | mapping → any | {} |  | Query variables; values may contain expressions. |
| `streams.<name>.soap` | **\*** when type: soap | block | null (off) |  | SOAP settings (soap streams). |
| `streams.<name>.soap.endpoint` | **\*** when type: soap | string |  |  | SOAP service path. |
| `streams.<name>.soap.action` | **\*** when type: soap | string |  |  | SOAPAction value. |
| `streams.<name>.soap.version` | optional | one of | 1.1 | 1.1 \| 1.2 | SOAP protocol version. |
| `streams.<name>.soap.envelope` | **\*** when type: soap | string |  |  | Request envelope template (XML, may contain expressions). |
| `streams.<name>.steps` | **\*** when type: report | block | null (off) |  | Create → poll → download steps (report streams). |
| `streams.<name>.steps.create` | **\*** when type: report | block |  |  | Request that starts the report. |
| `streams.<name>.steps.create.request` | **\*** when type: report | block |  |  | The request of this step. |
| `streams.<name>.steps.create.request.method` | optional | one of | GET | GET \| POST \| PUT \| PATCH | HTTP method. |
| `streams.<name>.steps.create.request.path` | optional | string | "" |  | Path appended to `source.base_url`; may contain `{{ … }}` expressions. |
| `streams.<name>.steps.create.request.url` | optional | string | null (off) |  | Absolute URL that replaces base_url + path (e.g. a download link from a previous step). |
| `streams.<name>.steps.create.request.params` | optional | mapping → any | {} |  | Query parameters; values may contain `{{ … }}` expressions. |
| `streams.<name>.steps.create.request.headers` | optional | mapping → string | {} |  | Extra headers for this request (merged over `source.headers`). |
| `streams.<name>.steps.create.request.json` | optional | any | null (off) |  | JSON request body (for POST/PUT/PATCH). |
| `streams.<name>.steps.create.request.conditional` | optional | one of | none | none \| etag \| last_modified | Conditional requests to skip unchanged resources (HTTP 304). |
| `streams.<name>.steps.create.extract` | optional | mapping → string | null (off) |  | Values to pick from the response (name → JMESPath) for later steps. |
| `streams.<name>.steps.poll` | optional | block | null (off) |  | Status polling until the report is ready. |
| `streams.<name>.steps.poll.request` | **\*** when type: report and when poll is set | block |  |  | Status request repeated until the report is ready. |
| `streams.<name>.steps.poll.request.method` | optional | one of | GET | GET \| POST \| PUT \| PATCH | HTTP method. |
| `streams.<name>.steps.poll.request.path` | optional | string | "" |  | Path appended to `source.base_url`; may contain `{{ … }}` expressions. |
| `streams.<name>.steps.poll.request.url` | optional | string | null (off) |  | Absolute URL that replaces base_url + path (e.g. a download link from a previous step). |
| `streams.<name>.steps.poll.request.params` | optional | mapping → any | {} |  | Query parameters; values may contain `{{ … }}` expressions. |
| `streams.<name>.steps.poll.request.headers` | optional | mapping → string | {} |  | Extra headers for this request (merged over `source.headers`). |
| `streams.<name>.steps.poll.request.json` | optional | any | null (off) |  | JSON request body (for POST/PUT/PATCH). |
| `streams.<name>.steps.poll.request.conditional` | optional | one of | none | none \| etag \| last_modified | Conditional requests to skip unchanged resources (HTTP 304). |
| `streams.<name>.steps.poll.until` | **\*** when type: report and when poll is set | string |  |  | Condition on the status response meaning 'ready' (status == 'DONE'); a missing field is undefined. |
| `streams.<name>.steps.poll.interval` | optional | duration | 10s |  | Wait between polls. |
| `streams.<name>.steps.poll.timeout` | optional | duration | 30m |  | Give up after this long. |
| `streams.<name>.steps.poll.fail_if` | optional | string | null (off) |  | Condition that means the report failed. |
| `streams.<name>.steps.poll.extract` | optional | mapping → string | null (off) |  | Values to pick from the final status response (e.g. the download URL). |
| `streams.<name>.steps.download` | optional | block | null (off) |  | Request that downloads the finished report. |
| `streams.<name>.steps.download.request` | **\*** when type: report and when download is set | block |  |  | The request of this step. |
| `streams.<name>.steps.download.request.method` | optional | one of | GET | GET \| POST \| PUT \| PATCH | HTTP method. |
| `streams.<name>.steps.download.request.path` | optional | string | "" |  | Path appended to `source.base_url`; may contain `{{ … }}` expressions. |
| `streams.<name>.steps.download.request.url` | optional | string | null (off) |  | Absolute URL that replaces base_url + path (e.g. a download link from a previous step). |
| `streams.<name>.steps.download.request.params` | optional | mapping → any | {} |  | Query parameters; values may contain `{{ … }}` expressions. |
| `streams.<name>.steps.download.request.headers` | optional | mapping → string | {} |  | Extra headers for this request (merged over `source.headers`). |
| `streams.<name>.steps.download.request.json` | optional | any | null (off) |  | JSON request body (for POST/PUT/PATCH). |
| `streams.<name>.steps.download.request.conditional` | optional | one of | none | none \| etag \| last_modified | Conditional requests to skip unchanged resources (HTTP 304). |
| `streams.<name>.steps.download.extract` | optional | mapping → string | null (off) |  | Values to pick from the response (name → JMESPath) for later steps. |
| `streams.<name>.decode` | optional | block | (block) |  | How the response body is parsed. |
| `streams.<name>.decode.format` | optional | one of | auto | auto \| json \| ndjson \| xml \| csv \| tsv \| excel \| parquet \| avro \| text \| hook | Response format; auto = decided from Content-Type and file extension. |
| `streams.<name>.decode.archive` | optional | one of | null (off) | zip \| gzip | Unpack an archive first (auto-detected when omitted). |
| `streams.<name>.decode.member` | optional | string | null (off) |  | Glob selecting files inside a zip archive. |
| `streams.<name>.decode.namespaces` | optional | mapping → string | null (off) |  | XML namespace prefixes used by the XPath selector. |
| `streams.<name>.decode.xml` | optional | block | null (off) |  | XML-specific options. |
| `streams.<name>.decode.xml.inherit_attributes` | optional | list of string | [] |  | Ancestor attributes copied onto each record (e.g. ECB `time`). |
| `streams.<name>.decode.delimiter` | optional | string | null (off) |  | CSV delimiter. |
| `streams.<name>.decode.header` | optional | boolean | null (off) |  | CSV has a header row. |
| `streams.<name>.decode.encoding` | optional | string | null (off) |  | Text encoding (e.g. utf-8, latin-1). |
| `streams.<name>.decode.quotechar` | optional | string | null (off) |  | CSV quote character. |
| `streams.<name>.decode.sheet` | optional | string or integer or any | null (off) |  | Excel sheet name or index. |
| `streams.<name>.decode.header_row` | optional | integer | null (off) |  | Excel header row number. |
| `streams.<name>.decode.line_regex` | optional | string | null (off) |  | Regex with named groups turning text lines into records. |
| `streams.<name>.decode.hook` | optional | string | null (off) | module.path:function | `module.path:function` parsing the body into records (format: hook). |
| `streams.<name>.records` | optional | string | null (off) |  | Where the records are: JMESPath (JSON) or XPath (XML); null = auto-detect. |
| `streams.<name>.scalar_field` | optional | string | value |  | Field name used when records are plain values, e.g. a list of ids. |
| `streams.<name>.paginate` | optional | block (by type) | (block) |  | Pagination strategy. |
| `streams.<name>.paginate.type` | optional | one of | none | none \| page_number \| offset_limit \| cursor \| next_url \| link_header \| time_window \| hook | Selects the paginate variant; each variant has its own fields below. |
| `streams.<name>.paginate[page_number].param` | optional | string | page |  | Query parameter carrying the page number. |
| `streams.<name>.paginate[page_number].size_param` | optional | string | null (off) |  | Query parameter carrying the page size; null = do not send. |
| `streams.<name>.paginate[page_number].size` | optional | integer | null (off) | >= 1 | Page size to request; also used to detect the last (short) page. |
| `streams.<name>.paginate[page_number].start` | optional | integer | 1 | >= 0 | Number of the first page. |
| `streams.<name>.paginate[page_number].total_pages_path` | optional | string | null (off) |  | JMESPath to the total page count; enables reconcile_total. |
| `streams.<name>.paginate[offset_limit].offset_param` | optional | string | offset |  | Query parameter carrying the offset. |
| `streams.<name>.paginate[offset_limit].limit_param` | optional | string | limit |  | Query parameter carrying the limit. |
| `streams.<name>.paginate[offset_limit].limit` | optional | integer | 100 | >= 1 | Records per page. |
| `streams.<name>.paginate[offset_limit].start` | optional | integer | 0 | >= 0 | First offset (use 1 for 1-based APIs). |
| `streams.<name>.paginate[offset_limit].total_path` | optional | string | null (off) |  | JMESPath to the total record count; enables reconcile_total. |
| `streams.<name>.paginate[cursor].cursor_path` | **\*** when paginate.type: cursor | string |  |  | JMESPath to the next cursor in the response. |
| `streams.<name>.paginate[cursor].param` | optional | string | cursor |  | Parameter that carries the cursor in the next request. |
| `streams.<name>.paginate[cursor].has_more_path` | optional | string | null (off) |  | JMESPath to a boolean 'more pages' flag, if the API has one. |
| `streams.<name>.paginate[cursor].in` | optional | one of | query | query \| body \| variables | Where the cursor is sent: query string, JSON body, or GraphQL variables. |
| `streams.<name>.paginate[cursor].variable` | optional | string | null (off) |  | GraphQL variable name for the cursor (when in: variables). |
| `streams.<name>.paginate[next_url].next_path` | optional | string | next |  | JMESPath to the next-page URL. |
| `streams.<name>.paginate[link_header].rel` | optional | string | next |  | Link relation that points to the next page. |
| `streams.<name>.paginate[time_window].window_size` | optional | duration | null (off) |  | Slice length (e.g. 1d). |
| `streams.<name>.paginate[time_window].inner` | optional | block (by type) | null (off) |  | Paginator used inside each slice. |
| `streams.<name>.paginate[time_window].inner.type` | **\*** when paginate.type: time_window and when inner is set | one of |  | none \| page_number \| offset_limit \| cursor \| next_url \| link_header \| time_window \| hook | Selects the inner variant; each variant has its own fields below. |
| `streams.<name>.paginate[time_window].inner[page_number].param` | optional | string | page |  | Query parameter carrying the page number. |
| `streams.<name>.paginate[time_window].inner[page_number].size_param` | optional | string | null (off) |  | Query parameter carrying the page size; null = do not send. |
| `streams.<name>.paginate[time_window].inner[page_number].size` | optional | integer | null (off) | >= 1 | Page size to request; also used to detect the last (short) page. |
| `streams.<name>.paginate[time_window].inner[page_number].start` | optional | integer | 1 | >= 0 | Number of the first page. |
| `streams.<name>.paginate[time_window].inner[page_number].total_pages_path` | optional | string | null (off) |  | JMESPath to the total page count; enables reconcile_total. |
| `streams.<name>.paginate[time_window].inner[offset_limit].offset_param` | optional | string | offset |  | Query parameter carrying the offset. |
| `streams.<name>.paginate[time_window].inner[offset_limit].limit_param` | optional | string | limit |  | Query parameter carrying the limit. |
| `streams.<name>.paginate[time_window].inner[offset_limit].limit` | optional | integer | 100 | >= 1 | Records per page. |
| `streams.<name>.paginate[time_window].inner[offset_limit].start` | optional | integer | 0 | >= 0 | First offset (use 1 for 1-based APIs). |
| `streams.<name>.paginate[time_window].inner[offset_limit].total_path` | optional | string | null (off) |  | JMESPath to the total record count; enables reconcile_total. |
| `streams.<name>.paginate[time_window].inner[cursor].cursor_path` | **\*** when paginate.type: time_window and when inner is set and when inner.type: cursor | string |  |  | JMESPath to the next cursor in the response. |
| `streams.<name>.paginate[time_window].inner[cursor].param` | optional | string | cursor |  | Parameter that carries the cursor in the next request. |
| `streams.<name>.paginate[time_window].inner[cursor].has_more_path` | optional | string | null (off) |  | JMESPath to a boolean 'more pages' flag, if the API has one. |
| `streams.<name>.paginate[time_window].inner[cursor].in` | optional | one of | query | query \| body \| variables | Where the cursor is sent: query string, JSON body, or GraphQL variables. |
| `streams.<name>.paginate[time_window].inner[cursor].variable` | optional | string | null (off) |  | GraphQL variable name for the cursor (when in: variables). |
| `streams.<name>.paginate[time_window].inner[next_url].next_path` | optional | string | next |  | JMESPath to the next-page URL. |
| `streams.<name>.paginate[time_window].inner[link_header].rel` | optional | string | next |  | Link relation that points to the next page. |
| `streams.<name>.paginate[time_window].inner[hook].hook` | **\*** when paginate.type: time_window and when inner is set and when inner.type: hook | string |  | module.path:function | `module.path:function` returning the next request or None. |
| `streams.<name>.paginate[hook].hook` | **\*** when paginate.type: hook | string |  | module.path:function | `module.path:function` returning the next request or None. |
| `streams.<name>.primary_key` | **\*** when deletes is set | list of string | null (off) |  | Field(s) identifying a record, used for deduplication and delete detection. |
| `streams.<name>.incremental` | optional | block | null (off) |  | Incremental loading (CDC); omit for full refresh. |
| `streams.<name>.incremental.cursor_field` | **\*** when incremental is set | string |  |  | Record field (dotted path) that increases when a record changes, e.g. updated_at. |
| `streams.<name>.incremental.cursor_type` | optional | one of | iso8601 | iso8601 \| epoch \| epoch_ms \| int \| date | How cursor values are compared. |
| `streams.<name>.incremental.param` | optional | string | null (off) |  | Request parameter that receives the window start; null = filter client-side only. |
| `streams.<name>.incremental.param_format` | optional | string | iso |  | Format of the window start sent in `param` (iso, epoch, date('%Y-%m-%d')). |
| `streams.<name>.incremental.end_param` | optional | string | null (off) |  | Request parameter for the window end, if the API supports an upper bound. |
| `streams.<name>.incremental.start` | optional | string or timestamp or date or integer or any | null (off) |  | Where the first run starts (literal or expression). |
| `streams.<name>.incremental.lookback` | optional | duration | 1h |  | Overlap re-read on every run, to catch late updates (exact duplicates are skipped). |
| `streams.<name>.incremental.safety_lag` | optional | duration | 1m |  | Window end stays this far behind 'now', to avoid in-flight writes. |
| `streams.<name>.incremental.window_size` | optional | duration | null (off) |  | Split long ranges into windows of this size. |
| `streams.<name>.full_refresh` | optional | block | null (off) |  | Snapshot settings for non-incremental streams. |
| `streams.<name>.full_refresh.grain` | optional | one of | day | day \| hour \| run | Snapshot granularity: a rerun within the same grain replaces that snapshot. |
| `streams.<name>.deletes` | optional | block | null (off) |  | Delete detection by periodic snapshot comparison. |
| `streams.<name>.deletes.mode` | optional | one of | snapshot_diff | snapshot_diff | Detect deletes by comparing full key snapshots. |
| `streams.<name>.deletes.every` | optional | duration | 7d |  | How often the extra snapshot pass runs. |
| `streams.<name>.matrix` | optional | mapping → list of any | null (off) |  | Run the stream once per value (each becomes a partition with its own state). |
| `streams.<name>.matrix_from` | optional | block | null (off) |  | Take partition values from another stream. |
| `streams.<name>.matrix_from.stream` | **\*** when matrix_from is set | string |  | pattern ^[a-z][a-z0-9_]{0,62}$ | Stream whose latest data provides the partition values. |
| `streams.<name>.matrix_from.field` | **\*** when matrix_from is set | string |  |  | Field of that stream used as the partition value. |
| `streams.<name>.parent` | optional | block | null (off) |  | Make this a child stream driven by a parent's records. |
| `streams.<name>.parent.stream` | **\*** when parent is set | string |  | pattern ^[a-z][a-z0-9_]{0,62}$ | Parent stream whose records drive this stream's requests. |
| `streams.<name>.parent.key` | **\*** when parent is set | string |  |  | Parent field used in the child request, as `{{ parent.<key> }}`. |
| `streams.<name>.parent.max_concurrency` | optional | integer | 10 | >= 1 | Parallel child requests. |
| `streams.<name>.parent.mode` | optional | one of | separate | separate \| embed | Land children as their own dataset, or embed them into the parent record. |
| `streams.<name>.pii` | optional | block | (block) |  | PII protection for this stream. |
| `streams.<name>.pii.fields` | optional | mapping → one of | {} |  | Explicit action per field path; wins over detection. |
| `streams.<name>.pii.detect` | optional | inherit or none or list of one of | inherit |  | Detectors for this stream: inherit the project's, none, or an explicit list. |
| `streams.<name>.integrity` | optional | block | {} |  | Extraction-completeness checks. |
| `streams.<name>.integrity.reconcile_total` | optional | block | null (off) |  | Compare the fetched count with the API's own total. |
| `streams.<name>.integrity.reconcile_total.path` | optional | string | null (off) |  | JMESPath to the API's total; null = the paginator's total path. |
| `streams.<name>.integrity.reconcile_total.tolerance` | optional | integer | 0 | >= 0 | Allowed difference between fetched and reported totals. |
| `streams.<name>.integrity.reconcile_total.action` | optional | one of | fail | warn \| fail | warn = commit and alert; fail = do not commit. |
| `streams.<name>.integrity.min_records` | optional | block | null (off) |  | Fail or warn when fewer records than expected arrive. |
| `streams.<name>.integrity.min_records.value` | **\*** when min_records is set | integer |  | >= 0 | Minimum records expected per window (empty-result guard). |
| `streams.<name>.integrity.min_records.action` | optional | one of | fail | warn \| fail | warn = commit and alert; fail = do not commit. |
| `streams.<name>.integrity.volume_collapse` | optional | block | null (off) |  | Warn when the count collapses versus recent runs. |
| `streams.<name>.integrity.volume_collapse.lookback_runs` | optional | integer | 7 | >= 1 | Recent committed runs used as the baseline. |
| `streams.<name>.integrity.volume_collapse.min_ratio` | optional | number | 0.2 | > 0; <= 1 | Alert when the count falls below this fraction of the baseline median. |
| `streams.<name>.integrity.volume_collapse.action` | optional | one of | warn | warn \| fail | warn = commit and alert; fail = do not commit. |
| `streams.<name>.integrity.max_rejected_ratio` | optional | block | null (off) |  | Fail or warn when too many records are rejected. |
| `streams.<name>.integrity.max_rejected_ratio.value` | **\*** when max_rejected_ratio is set | number |  | >= 0; <= 1 | Highest acceptable share of unparseable or keyless records. |
| `streams.<name>.integrity.max_rejected_ratio.action` | optional | one of | fail | warn \| fail | warn = commit and alert; fail = do not commit. |
| `streams.<name>.destination` | optional | block | (block) |  | Where and how this stream lands (inherits project → profile → source). |
| `streams.<name>.destination.url` | optional | string | file://./lake |  | Lake root: file://, s3://, gs://, abfs:// or memory://. |
| `streams.<name>.destination.format` | optional | one of | ndjson | ndjson \| csv \| parquet \| avro | Output file format. |
| `streams.<name>.destination.compression` | optional | one of | gzip | none \| gzip \| zstd \| snappy | File compression (snappy only for parquet/avro). |
| `streams.<name>.destination.part_max_records` | optional | integer | 100000 | >= 1 | Roll over to a new part file after this many records. |
| `streams.<name>.destination.part_max_bytes` | optional | size | 128MB |  | Roll over to a new part file after this many bytes (before compression). |
| `streams.<name>.destination.supersede_order` | optional | one of | gap_first | gap_first \| dup_first | Rerun swap order for file-listing readers: brief gap (default) or brief duplicates. |
| `streams.<name>.destination.metadata_prefix` | optional | string | _due_ | min length 1 | Prefix of the metadata columns added to every record. |
| `streams.<name>.destination.storage_options` | optional | mapping → any | {} |  | Options passed to the storage backend (e.g. AWS profile, endpoint). |
| `streams.<name>.limits` | optional | block | (block) |  | Safety limits (inherit from the source). |
| `streams.<name>.limits.max_requests` | optional | integer | null (off) | >= 1 | Stop cleanly (no commit) after this many requests. |
| `streams.<name>.limits.max_pages` | optional | integer | null (off) | >= 1 | Stop cleanly after this many pages. |
| `streams.<name>.limits.max_records` | optional | integer | null (off) | >= 1 | Stop cleanly after this many records. |
| `streams.<name>.limits.max_runtime` | optional | duration | null (off) |  | Stop cleanly after this long. |

