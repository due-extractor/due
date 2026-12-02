# Reliability

APIs time out, throttle, return garbage and go down. DUE deals with each of these at the cheapest layer that can fix it, and stops cleanly when nothing can.

## Rate limits

```yaml
source:
  rate_limit:
    requests_per_second: 5
    burst: null              # default: half the rate
    max_concurrency: 4       # requests in flight per host
    adaptive: true           # obey Retry-After, X-RateLimit-Remaining/Reset, a body backoff field
    backoff_field: null      # e.g. backoff (Stack Exchange)
    scope: machine           # machine | process
```

- **Shared across processes.** With `scope: machine` (the default), every DUE process on the machine shares one budget per API host: three Airflow tasks hitting the same API get 5 requests per second between them, not 15. With `process`, each run has its own.
- **Adaptive.** When the API says to slow down (`Retry-After`, `X-RateLimit-Remaining` close to zero, or a body field such as Stack Exchange's `backoff`), DUE waits as told, and with `scope: machine` the other processes wait too.
- **Long waits fail fast.** If an API asks for a wait longer than 15 minutes (a daily quota, say), the request fails at once with the requested wait and the time to run again, instead of keeping the run busy for hours.

## Retries, in four layers

| Layer | Handles | Setting |
|---|---|---|
| **Request** | timeouts, connection errors, 408, 429 and 5xx | `retry.max_attempts` (5), with exponential `backoff` and jitter |
| **Page** | a response that fails to decode | fetched again, 3 tries in all; then `retry.on_poison_page` |
| **Stream** | a stream that fails transiently even after request retries | `retry.stream_attempts` (2): the whole stream is tried again after a pause, resuming from its last checkpoint |
| **Run** | anything else, after you've looked at it | `due retry <run_id>` reruns only the failed units |

```yaml
retry:
  max_attempts: 5
  backoff: { initial: 1s, max: 60s, multiplier: 2, jitter: full }
  retry_on: [timeout, connect, 408, 429, 500, 502, 503, 504]
  circuit_breaker: { failures: 10, cooldown: 2m }
  stream_attempts: 2
  on_poison_page: fail       # fail | skip
  timeout: { connect: 10s, read: 60s }
```

- **What isn't retried:** other 4xx errors, auth failures after one token refresh, configuration errors, failed integrity checks, safety limits and memory-budget stops. Trying again can't fix those.
- **Circuit breaker.** After 10 consecutive failures against a host, requests fail fast for the cooldown, then one trial request decides whether to carry on. 429s don't count towards it.
- **Poison pages.** With `on_poison_page: skip`, a page that still can't be decoded after 3 tries goes to `_rejected/` with its raw body, a `page.poisoned` alert fires, and the stream carries on with the next page. That works with `none`, `page_number`, `offset_limit` and `time_window` paging. Cursor, next-URL, Link-header and hook paging take the next request from the page itself, so they can't skip one; `due validate` rejects `skip` for them.

## Safety limits

```yaml
limits: { max_requests: 10000, max_pages: 2000, max_records: 5000000, max_runtime: 30m }
```

Set per source or per stream (and `run.limits.max_runtime` for the whole run). Reaching one stops the unit cleanly, commits nothing partial, fires a `limit.exceeded` alert and exits with code 3. Use them to protect quotas and bills.

## Crashes and concurrent runs

- **Kill it any time.** A load is staged and committed atomically (see [Concepts](concepts.md#the-commit-protocol)). A crash leaves the previous data current, and the next run cleans up or resumes.
- **Locks.** Each stream holds a lease lock in the lake while it loads, so two runs never write the same stream. `run.lock.mode: wait` (the default) waits up to `wait_timeout` for the other run; `skip` skips the stream with a `lock.skipped` event. A lock left by a killed process expires after its `ttl`; `due unlock` releases one at once.

## Networks

```yaml
network:
  proxy: "${HTTPS_PROXY}"
  ca_bundle: ./certs/corp.pem
  client_cert: { cert: ./certs/me.crt, key: ./certs/me.key, password: "${KEY_PASS}" }
  verify: true
  http2: true                 # used when the http2 extra is installed, else HTTP/1.1
```

`If-None-Match` and `If-Modified-Since` requests (`request.conditional: etag | last_modified`) skip resources that haven't changed.
