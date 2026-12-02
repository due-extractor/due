# Install

DUE is a Python command-line tool. It runs on Linux, Windows and macOS with Python 3.12, 3.13 or 3.14.

The PyPI package is `due-extractor`; the command and the Python package are both `due`.

## With pipx or uv (recommended)

Either tool installs DUE into its own environment and puts `due` on your `PATH`:

```console
pipx install due-extractor
# or
uv tool install due-extractor
```

Check it:

```console
$ due --version
DUE 1.0.0 · by Abhishek Manjunatha
```

## With pip

Inside a virtual environment:

```console
python -m venv .venv
. .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install due-extractor
```

## Extras

The core is small on purpose (ADR-009). Features with heavy dependencies are extras you add when you need them:

| Extra | Adds |
|---|---|
| `parquet` | Parquet output and input (pyarrow) |
| `avro` | Avro output and input |
| `s3`, `gcs`, `azure` | Amazon S3, Google Cloud Storage, Azure Data Lake / Blob Storage |
| `query` | `due query`: SQL over the lake with DuckDB |
| `ui` | `due ui`: the local web UI |
| `xml` | faster XML parsing (lxml) |
| `excel` | Excel input |
| `zstd` | zstd compression |
| `http2` | HTTP/2 |
| `keyring` | secrets from the OS keyring (`${keyring:…}`) |
| `secrets-aws`, `secrets-gcp`, `secrets-azure` | secrets from AWS Secrets Manager, Google Secret Manager or Azure Key Vault |
| `otel` | OpenTelemetry metrics |
| `all` | everything above |

```console
pipx install "due-extractor[parquet,s3,query]"
# add one later
pipx inject due-extractor "due-extractor[ui]"
```

When a feature needs an extra you don't have, DUE stops before doing any work and tells you which one to add.

## Behind a corporate proxy

DUE honours `HTTPS_PROXY`, `HTTP_PROXY` and `NO_PROXY`. A project can also set a proxy, a corporate CA bundle and a client certificate under `network:` (see the [spec reference](../design/SPEC_V1.md)).

## Next

[Build your first project](first-project.md).
