# DUE Local UI: Wireframes

<sub>DUE · by Abhishek Manjunatha</sub>

_Approved · 2026-11-27 · Implements plan §4.8, ADR-008_

## Design principles
- **Mandatory and validation markers come from the field catalog (Change 7).** Every input shows `*` (mandatory), `* when …` (conditional) or *optional · default X*, with its description as help text. Inline validation uses the same rules as `due validate`. Placeholder inputs use the `params` declarations for type, pattern and allowed values, and secret inputs are masked.
- **One question per screen.** The wizard goes from left to right, and every step shows a live result (a probe or a preview) before you move on.
- **Show the YAML.** A collapsible right-hand panel shows the spec being built, line by line. It's how "no code" users quietly learn the format.
- **Never hide a failure.** Errors show the HTTP status, a redacted request and a suggested fix.
- **Branding:** the **DUE** wordmark sits top-left, with *by Abhishek Manjunatha* in small muted text under it. The footer repeats it with the version. The wordmark is a bold geometric sans; the byline is about 11 px, weight 400, in the muted colour.
- **Visual system:**
  - neutral background with one accent colour
  - status colours: green ok, amber warn, red fail
  - light and dark themes, following the OS
  - keyboard navigable
  - no external fonts or CDNs (everything is vendored)

---

## 1. Home: sources and recent runs
```
┌──────────────────────────────────────────────────────────────────────────────────┐
│ DUE                                     Project: my-lake ▾   Profile: dev ▾   ⚙  │
│ by Abhishek Manjunatha                                                           │
├──────────────────────────────────────────────────────────────────────────────────┤
│ Sources                                                     [ + New source ]     │
│ ┌──────────────┬──────────┬───────────┬─────────────┬──────────────┬──────────┐  │
│ │ Source       │ Streams  │ Last run  │ Status      │ Next run     │          │  │
│ ├──────────────┼──────────┼───────────┼─────────────┼──────────────┼──────────┤  │
│ │ github       │ 2        │ 06:00     │ ● ok        │ tomorrow 6:00│ Run ▸ ⋯  │  │
│ │ usgs         │ 1        │ 06:05     │ ▲ 1 warning │ every 15 min │ Run ▸ ⋯  │  │
│ │ hackernews   │ 2        │ yesterday │ ✖ failed    │ —            │ Run ▸ ⋯  │  │
│ └──────────────┴──────────┴───────────┴─────────────┴──────────────┴──────────┘  │
│                                                                                  │
│ Recent runs                                                    [ View all → ]    │
│  01JD8… github   ● 12,431 rows  1m 12s   inserted 912 · updated 88               │
│  01JD7… usgs     ▲ volume.collapsed: 41 rows vs median 1,980 (warn)              │
│  01JD6… hackernews ✖ AuthError 401 on items → [Open report]                       │
├──────────────────────────────────────────────────────────────────────────────────┤
│ DUE 0.9.0 · by Abhishek Manjunatha · local only (127.0.0.1)                      │
└──────────────────────────────────────────────────────────────────────────────────┘
```

## 2. New source wizard: step 1, connect
```
 ① Connect ─ ② Auth ─ ③ Request & pages ─ ④ Records ─ ⑤ Keys & incremental ─ ⑥ Integrity & PII ─ ⑦ Destination & schedule ─ ⑧ Review
┌─────────────────────────────────────────────────────┬────────────────────────────┐
│ How do you want to start?                           │ YAML ▾                     │
│ ( ) Paste a URL          ( ) Paste a curl command   │ spec_version: 1            │
│ ( ) Import OpenAPI/Swagger ( ) Import Postman / HAR │ source:                    │
│                                                     │   name: github             │
│ URL  [ https://api.github.com/repos/x/y/issues   ]  │   base_url: https://api…   │
│ Name [ github ]                                     │ streams:                   │
│                                [ Probe ▸ ]          │   issues:                  │
│ ✔ 200 OK · application/json · 30 items · 412 ms     │     request:               │
│   Detected: array of objects · Link header paging   │       path: /repos/x/y/…   │
│                                       [ Next → ]    │                            │
└─────────────────────────────────────────────────────┴────────────────────────────┘
```

## 3. Step 2: auth
```
┌─────────────────────────────────────────────────────┐
│ Authentication   [ None ▾ ]  None · API key · Bearer · Basic · OAuth2 · Login chain │
│ Bearer token     [ ●●●●●●●●●●●●  ]  Store in: (•) OS keyring ( ) env var GITHUB_TOKEN │
│ ⓘ Secrets are never written into the YAML; it will contain ${keyring:due/github}.   │
│                                [ Test auth ▸ ]  ✔ 200 · rate limit 4,987/5,000       │
└─────────────────────────────────────────────────────┘
```

## 4. Step 3: request and pagination
```
┌───────────────────────────────────────────────────────────────────────────────┐
│ Method [GET ▾]  Path [ /repos/{{ partition.repo }}/issues ]                   │
│ Query params  state=all  per_page=100  sort=updated  [+ add]                  │
│ Run for several values (matrix)?  repo: [python/cpython] [pandas-dev/pandas] + │
│ Pagination [ Link header ▾ ]   (auto-detected ✓)                              │
│   Limits: max pages [ 500 ]  max requests [ 10000 ]                           │
│                                    [ Run doctor ▸ ]                           │
│ ✔ terminates after 14 pages   ✔ no overlap between pages                      │
│ ▲ ordering not stable without sort=updated → added for you                    │
└───────────────────────────────────────────────────────────────────────────────┘
```

## 5. Step 4: records preview
```
┌───────────────────────────────────────────────────────────────────────────────┐
│ Records are at  [ $ ▾ ]  (JMESPath / XPath)        Format: JSON (auto)        │
│ Preview (first 50) · records land exactly as returned (EL, no transforms)     │
│ ┌──────┬───────────────────────┬────────┬────────────┬──────────────────────┐ │
│ │ id   │ title                 │ state  │ user.login │ updated_at           │ │
│ ├──────┼───────────────────────┼────────┼────────────┼──────────────────────┤ │
│ │ 1201 │ Fix pagination bug    │ open   │ alice      │ 2026-11-27T05:59:01Z │ │
│ │ …    │                       │        │            │                      │ │
│ └──────┴───────────────────────┴────────┴────────────┴──────────────────────┘ │
│ Fields found: 42 (nested shown as user.login) · reported total: 1,312          │
└───────────────────────────────────────────────────────────────────────────────┘
```

## 6. Step 5: keys and incremental
```
│ Primary key      [ id ▾ ]   (suggested: unique in 100% of preview)            │
│ Load type        (•) Incremental  ( ) Full refresh every [day ▾]              │
│ Cursor field     [ updated_at ▾ ]  type: ISO-8601 (detected)                  │
│ Send as param    [ since ]  Start from [ 2024-01-01 ]  Lookback [ 1h ]        │
│ Detect deletes   ☐ weekly snapshot comparison                                 │
│ ⓘ Reruns never duplicate data: each window replaces itself atomically.        │
```

## 7. Step 6: integrity and PII
```
│ PII found in preview:  user.email (email) → [ Hash ▾ ]   body (free text) → [ Allow ▾ ] │
│ Completeness checks (did we get everything the API had?)                                │
│  ☑ Reconcile with API total (total_count)            on mismatch [ Fail ▾ ]             │
│  ☑ Alert if fewer than [ 1 ] records                 [ Fail ▾ ]                          │
│  ☑ Alert if volume drops below [ 20 ]% of recent runs [ Warn ▾ ]                         │
│  ☑ Fail if more than [ 1 ]% records unparseable / missing key                            │
│ ⓘ Business data-quality rules and schema changes are handled downstream (dbt, etc.).    │
```

## 8. Step 7: destination and schedule
```
│ Destination  [ Local folder ▾ ]  Local · Amazon S3 · Google Cloud Storage · Azure ADLS │
│ Path         [ ./lake ]        Format [ Parquet ▾ ]  Compression [ zstd ▾ ]           │
│              [ Test write ▸ ]  ✔ can write, lock & conditional-write supported         │
│ Schedule     [ Every day ▾ ] at [ 06:00 ]  → Windows Task Scheduler                    │
│ Alerts       ☑ Slack #data-alerts on failure / integrity  ☐ email on success           │
```

## 9. Step 8: review and save
```
│ ✔ Spec valid   ✔ Doctor passed (1 auto-fix)   Estimated: 14 requests · ~6 s · 1,312 rows │
│ YAML (editable)                                                                      │
│  …full spec…                                                                         │
│ [ Save ]  [ Save & run now ▸ ]  [ Save & schedule ]                                  │
```

## 10. Run detail (live, via server-sent events)
```
┌───────────────────────────────────────────────────────────────────────────────┐
│ Run 01JD8…  github · prod · started 06:00:01            ● running  00:41      │
│ issues  repo=python/cpython   ████████████░░░░  page 11/≈14   9,812 rows      │
│ issues  repo=pandas-dev/pandas ███████████████  ✔ committed 3,201 rows         │
│ Events                                                                        │
│  06:00:02 lock acquired · 06:00:40 reconcile_total ✔ 9,812 = 9,812             │
│ [ Open HTML report ]  [ Retry failed ]  [ View in lake ]                       │
└───────────────────────────────────────────────────────────────────────────────┘
```

## 11. Settings
Profiles · destinations · alert channels (with a "Send test alert" button) · PII defaults · retention · network (proxy/CA/mTLS) · branding footer in alerts (on/off).
