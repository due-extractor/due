# ADR-009: Small core, optional extras

**Status:** Accepted · 2026-11-27 · Implements NFR1

## Decision
**Core dependencies (9):**
- `httpx`
- `pydantic`
- `typer` (which brings `rich`)
- `pyyaml`
- `jinja2`
- `jmespath`
- `fsspec`
- `defusedxml`
- `ulid-py` (or a vendored ULID implementation)

**The standard library handles:** CSV, gzip, zip, SQLite spill, ElementTree XML with simple XPath, hashing, SMTP, and Windows/cron scheduling.

| Extra | Adds |
|---|---|
| `s3` | s3fs |
| `gcs` | gcsfs |
| `azure` | adlfs, azure-identity |
| `parquet` | pyarrow |
| `avro` | fastavro |
| `xml` | lxml (full XPath, faster streaming parse) |
| `http2` | httpx[http2] (h2). `network.http2: true` means "use HTTP/2 when this extra is installed" |
| `excel` | openpyxl |
| `zstd` | zstandard |
| `query` | duckdb |
| `ui` | starlette, uvicorn, ruamel.yaml |
| `keyring` | keyring |
| `secrets-aws` / `secrets-gcp` / `secrets-azure` | the boto3 / google-cloud-secret-manager / azure-keyvault-secrets clients |
| `otel` | opentelemetry-sdk + exporter |
| `all` | everything |

**When a feature needs an extra that isn't installed,** DUE fails with an actionable message, for example: `Parquet output needs: pipx inject due-extractor "due-extractor[parquet]"`.

## Consequences
- A core `pipx install due-extractor` stays small and fast.
- CI runs the test suite twice: once with core only, once with `[all]`.
