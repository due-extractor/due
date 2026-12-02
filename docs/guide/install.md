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

## With Docker

Each release is published as an image for `linux/amd64` and `linux/arm64`:

```console
docker pull ghcr.io/abhishekmanjunatha/due:latest
docker run --rm ghcr.io/abhishekmanjunatha/due --version
```

The image runs `due` as its entrypoint, in `/project`. Mount your project there, and pass your own user id so the files DUE writes are yours:

```console
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/project" ghcr.io/abhishekmanjunatha/due run
```

- **Included:** Parquet, Avro, S3, GCS, Azure, `due query` (DuckDB), zstd, XML, Excel, HTTP/2, OpenTelemetry and the AWS, Google and Azure secret managers. Not included: the local UI and the OS keyring, which don't fit a container.
- **Secrets** come from the environment (`-e GITHUB_TOKEN`, `--env-file .env`) or a cloud secret manager.
- **Memory:** with a container memory limit (`--memory 1g`, a Kubernetes limit), DUE uses it as its memory budget automatically.
- **Tags:** the exact version (`1.0.0`), the minor version (`1.0`) and `latest`. Pin the exact version in production.
- The image is about 800 MB, mostly pyarrow, DuckDB and the cloud SDKs. For a smaller one, build your own from the Dockerfile with fewer extras: `docker build --build-arg EXTRAS="parquet s3" -t due .`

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
