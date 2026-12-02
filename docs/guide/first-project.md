# Your first project

This takes a few minutes. You'll draft a source from a public API, check it, load it into a local lake and query it. It uses [DummyJSON](https://dummyjson.com), which needs no key.

## 1. Draft a project from a URL

```console
$ due init demo --from-url "https://dummyjson.com/users?limit=30&skip=0"
✔ created demo/due_project.yaml
✔ drafted demo/sources/dummyjson.yaml with 1 stream(s)
  dummyjson.users: records users, key id, paginate offset_limit
✔ the draft passes `due validate`
next: due preview dummyjson.users -C demo
```

`due init` called the URL, worked out where the records are, which field identifies a record and how the API pages, and wrote a draft. It also flagged the PII it saw. Open `demo/sources/dummyjson.yaml`:

```yaml
spec_version: 1
source:
  name: dummyjson
  base_url: https://dummyjson.com
streams:
  users:
    request: {path: /users, params: {limit: 30, skip: 0}}
    records: users
    paginate: {type: offset_limit, offset_param: skip, limit_param: limit, limit: 30, total_path: total}
    primary_key: id
    full_refresh: { grain: day }
    # PII seen in the sample: email (email), phone (phone), ip (ip), bank.cardNumber (card). Decide explicitly, e.g.:
    # pii: { fields: {email: hash, phone: hash, ip: hash, bank.cardNumber: hash} }
```

- `records: users` is where the records are in each response.
- `paginate` says how to get the next page. With `total_path: total`, DUE also checks at the end that it fetched as many records as the API said it has.
- `primary_key: id` identifies a record, for deduplication and for comparing runs.
- `full_refresh: { grain: day }` means each run takes a complete snapshot, and runs on the same day replace that day's snapshot. For APIs that can filter by "changed since", use [incremental loads](incremental.md) instead.

`due init` also accepts `--from-curl`, `--from-har`, `--from-postman` and `--from-openapi`. Credentials it finds become `${…}` placeholders, never literal values.

## 2. Check it

```console
$ due validate demo
✔ profile dev: 1 source(s), 1 stream(s)
✔ valid (0 error(s), 0 warning(s))
```

`due validate` checks every file against the spec: unknown keys (with "did you mean"), types, references between streams, templates and secret syntax. It needs no network.

`due preview` fetches real records and writes nothing:

```console
$ due preview dummyjson.users -C demo -n 3
┌──┬──────────┬─────────┬───┬────────────────────────────────┬────────────────┐
│… │ firstNa… │ lastNa… │ … │ email                          │ phone          │
├──┼──────────┼─────────┼───┼────────────────────────────────┼────────────────┤
│1 │ Emily    │ Johnson │ … │ emily.johnson@x.dummyjson.com  │ +81 965-431-30…│
│2 │ Michael  │ Willia… │ … │ michael.williams@x.dummyjson.… │ +49 258-627-66…│
│3 │ Sophia   │ Brown   │ … │ sophia.brown@x.dummyjson.com   │ +81 210-652-27…│
└──┴──────────┴─────────┴───┴────────────────────────────────┴────────────────┘
```

`due doctor dummyjson.users -C demo` goes further: it checks auth, that paging ends, that pages don't overlap, that the order is stable, and how much rate-limit headroom you have.

## 3. Run it

DUE prints its tables with borders; they're shown plainly and with fewer columns here.

```console
$ due run -C demo
stream            window          status     written  ins/upd  rejected  pages
dummyjson.users   full@2026-12-02 committed  208      208/0    0         7
memory: peak 73 MB of 512 MB budget (default, no container limit found)
pii.detected dummyjson.users: PII (email) in field 'email' → hash; add a pii.fields rule to decide
pii.detected dummyjson.users: PII (phone) in field 'phone' → hash; add a pii.fields rule to decide
report: _due/runs/01M8V9TVN62BJ75JNYYWD5EF5P.html
```

The 208 users are in `demo/lake/`. Emails and phone numbers were hashed before anything was written, because the project's `pii.detect` found them. The `pii.detected` events tell you to make that choice explicit with a `pii.fields` rule (see [Integrity and PII](data-quality.md)).

The run wrote an HTML report beside its summary. `due report <run_id> --open -C demo` opens it.

## 4. Query it

With the `query` extra:

```console
$ due query "SELECT firstName, lastName, age FROM dummyjson__users__latest ORDER BY age DESC LIMIT 3" -C demo
firstName  lastName  age
Brayden    Hill      46
Mateo      Perez     46
Logan      Lee       46
3 row(s)
```

Each stream has two views: `<source>__<stream>` with every current record, and `<source>__<stream>__latest` with one row per key.

## 5. Look at what landed

```text
demo/lake/
  _due/runs/<run_id>.json, <run_id>.html             run summary and report
  dummyjson/users/
    data/dt=2026-12-02/win=full_at_2026-12-02/att=<attempt>/part-00000.ndjson.gz
    _due/state/_default.json                         progress (watermark, history, cost)
    _due/current/_default/full_at_2026-12-02.json    which attempt is current for the window
    _due/manifests/<attempt>.json                    what each attempt wrote, counts, checks
```

Consumers read `data/`, ideally through the `current` pointers or the `latest` view. [Concepts](concepts.md) explains the layout.

## Next steps

- Run again: today's window is replaced, not duplicated. `due runs -C demo` lists the history, and `due diff <run_a> <run_b> -C demo` compares two runs row by row.
- Add a `prod` profile that writes Parquet to S3 (see [Concepts](concepts.md)).
- [Schedule it](scheduling.md).
