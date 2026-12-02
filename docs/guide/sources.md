# Describing an API

A source file describes one API (`source:`) and the datasets you load from it (`streams:`). Every example on this page is a working connector from DUE's own test suite. Each setting is listed in the [spec reference](../design/SPEC_V1.md) and the [field reference](../design/SPEC_V1_FIELDS.md), or with `due spec fields source.auth`.

## The request and the records

```yaml
spec_version: 1
source:
  name: stackexchange
  base_url: https://api.stackexchange.com/2.3
  rate_limit: { requests_per_second: 1, adaptive: true, backoff_field: backoff }
streams:
  questions:
    request: { path: /questions, params: { site: stackoverflow, order: desc, sort: activity } }
    records: items
    paginate: { type: page_number, param: page, size_param: pagesize, size: 50, start: 1 }
    primary_key: question_id
    full_refresh: { grain: hour }
```

- `request` takes `method` (GET by default), `path`, `params`, `headers` and a JSON body (`json:`). Any value may use `{{ … }}` templates. `url:` replaces `base_url` + `path`.
- `records` says where the records are: a JMESPath for JSON (`items`, `data.users`), an XPath for XML, or `"$"` for the whole body. Without it, DUE tries `data`, `results`, `items`, `records`, `list` and `value`.
- A list of plain values, such as `[8863, 8864]`, becomes records like `{"value": 8863}`. `scalar_field: id` renames the field.
- `primary_key` is a field path, or a list for a composite key: `[time, currency]`. Nested fields use dots: `properties.id`.

## Authentication

```yaml
auth: { type: api_key, in: header, name: X-API-Key, value: "${API_KEY}" }   # or in: query
auth: { type: bearer, token: "${GITHUB_TOKEN:-}" }
auth: { type: basic, username: "${USER}", password: "${PASS}" }
auth: { type: oauth2_client_credentials, token_url: https://login.example.com/token,
        client_id: "${CLIENT_ID}", client_secret: "${CLIENT_SECRET}", scopes: [read] }
```

- An `api_key` or `bearer` value that resolves to an empty string, such as `${GITHUB_TOKEN:-}`, sends no credential. One spec then works for anonymous and authenticated use.
- **Login chains** call a login endpoint first and use its response:

    ```yaml
    auth:
      type: chain
      steps:
        login:
          request: { method: POST, path: /auth/login, json: { user: "${USER}", pass: "${PASS}" } }
      apply: { header: Authorization, value: "Bearer {{ steps.login.access_token }}" }
      ttl: 50m
      refresh_on: [401]
    ```

- **Hooks** cover anything else, such as request signing: `auth: { type: hook, hook: "hooks.mycorp:sign" }`, where `hooks/mycorp.py` has `def sign(request, ctx)` and returns the request.

## Pagination

| `type` | For APIs that… |
|---|---|
| `none` | return everything in one response |
| `page_number` | take a page number (`param`, `size_param`, `size`, `start`, `total_pages_path`) |
| `offset_limit` | take an offset and a limit (`offset_param`, `limit_param`, `limit`, `start`, `total_path`) |
| `cursor` | return a cursor for the next page (`cursor_path`, `param`, `has_more_path`; the cursor can go in the query, the body or GraphQL variables) |
| `next_url` | return the next page's URL in the body (`next_path`) |
| `link_header` | send a `Link: <…>; rel="next"` header |
| `time_window` | take a time range; DUE splits the range into windows (`window_size`) and can page inside each |
| `hook` | page in some other way: your function returns the next request, or `None` |

Every style stops at the natural end (an empty page, no cursor, no next link, the reported total). A repeated page, cursor or URL is detected and stops the stream with an error, so a misbehaving API can't loop forever. With `total_path`, DUE also checks that it fetched as many records as the API reported.

## Stream types

**GraphQL:**

```yaml
countries:
  type: graphql
  graphql:
    endpoint: /graphql
    query: |
      query { countries { code name capital currency continent { code name } } }
  records: data.countries
  paginate: { type: none }
  primary_key: code
  full_refresh: { grain: day }
```

For paged GraphQL, use `paginate: { type: cursor, cursor_path: data.x.pageInfo.endCursor, has_more_path: data.x.pageInfo.hasNextPage, in: variables, variable: after }`.

**SOAP:** the envelope is a template; the response is XML.

```yaml
add:
  type: soap
  soap:
    endpoint: /calculator.asmx
    action: http://tempuri.org/Add
    envelope: |
      <soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/">
        <soap:Body><Add xmlns="http://tempuri.org/"><intA>{{ partition.a }}</intA><intB>2</intB></Add></soap:Body>
      </soap:Envelope>
  decode: { format: xml, namespaces: { t: "http://tempuri.org/" } }
  records: "//t:AddResponse"
  matrix: { a: [40, 1000] }
  full_refresh: { grain: run }
```

**Files:** a download is streamed to disk, then decoded. This one is an XML file where each rate inherits the `time` attribute of its parent element:

```yaml
eurofxref_daily:
  type: file
  request: { path: /stats/eurofxref/eurofxref-daily.xml }
  decode:
    format: xml
    namespaces: { e: http://www.ecb.int/vocabulary/2002-08-01/eurofxref }
    xml: { inherit_attributes: [time] }
  records: "//e:Cube[@currency]"
  primary_key: [time, currency]
  full_refresh: { grain: day }
```

**Report APIs** (start a job, wait for it, download the result):

```yaml
id_mapping:
  type: report
  steps:
    create:
      request: { method: POST, path: /idmapping/run, params: { ids: "P05067,P04637", from: UniProtKB_AC-ID, to: Gene_Name } }
      extract: { job: jobId }
    poll:
      request: { path: "/idmapping/status/{{ steps.create.job }}" }
      until: "jobStatus == 'FINISHED' or results is defined"
      fail_if: "jobStatus == 'ERROR'"
      interval: 2s
      timeout: 2m
    download:
      request: { path: "/idmapping/results/{{ steps.create.job }}", params: { size: 500 } }
  records: results
  primary_key: [from, to]
```

`extract` picks values from a step's response for later steps (`steps.create.job`). `until` and `fail_if` test the status response; a field it doesn't have counts as undefined, so `results is defined` tests for it. `download.request.url` can take a link from the status response, such as `"{{ steps.poll.url }}"`.

**Child streams** make one request per record of another stream:

```yaml
top_story_ids:
  request: { path: /topstories.json }
  records: "$"
  scalar_field: id
  primary_key: id
  full_refresh: { grain: hour }
stories:
  parent: { stream: top_story_ids, key: id, max_concurrency: 10, mode: separate }
  request: { path: "/item/{{ parent.id }}.json" }
  records: "$"
  primary_key: id
  full_refresh: { grain: hour }
```

The parent runs first; the child reads the records the parent committed in the same run (or the parent's latest data when the parent isn't selected).

## Decoding

`decode.format` is `auto` by default, chosen from the Content-Type and file extension. You can set `json`, `ndjson`, `csv` (with `delimiter`, `header`, `encoding`, `quotechar`), `tsv`, `xml` (with `namespaces`), `excel` (`sheet`, `header_row`), `parquet`, `avro` or `text` (`line_regex`). Zip and gzip archives are opened automatically; `member: "*.csv"` picks files inside one. A `hook` format parses anything proprietary.

XML elements become records: attributes and leaf children become fields, and repeated children become lists.

## Many similar requests: `matrix`

`matrix` runs a stream once per value, each as its own **partition** with its own progress:

```yaml
matrix: { repo: [python/cpython, pandas-dev/pandas] }
request: { path: "/repos/{{ partition.repo }}/issues" }
```

Several keys give every combination. `matrix_from: { stream: accounts, field: id }` takes the values from another stream's latest data.

## Hooks

Hooks are Python functions in the project's `hooks/` folder, for the few things YAML can't express: signing requests (`auth`), unusual paging (`paginate`) and proprietary formats (`decode`). They only help DUE *read* an API. There are no hooks for transforming records: DUE lands records as returned.

## Checking a source

| Command | What it tells you |
|---|---|
| `due validate` | the files are valid (offline) |
| `due preview source.stream` | the first records, from the live API, writing nothing |
| `due doctor source.stream` | auth works, paging ends, pages don't overlap, the order is stable, the rate-limit headroom |
| `due discover source.stream` | the fields seen, and suggested `primary_key`, `cursor_field` and PII rules |
| `due test record source.stream` | records real responses (secrets redacted) to replay offline in CI with `due test replay` |
