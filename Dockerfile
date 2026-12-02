# syntax=docker/dockerfile:1
# DUE container image · by Abhishek Manjunatha
#
#   docker build -t due .
#   docker run --rm -v "$PWD:/project" due run            # the project is mounted at /project
#
# Two stages: the build stage installs the exact versions in uv.lock (with hashes) into /opt/due; the
# runtime stage is the same Python base with only that environment, running as a non-root user.
# Base and uv are pinned (by digest / version) and at least 2 weeks old when adopted; move them on together.

ARG PYTHON_IMAGE=python:3.12.15-slim-trixie@sha256:a0f57064cbdcd6285fa45f51237ab0b35ea8ebaed06a1f5973e89e19dfb86704
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.12.17

FROM ${UV_IMAGE} AS uv

FROM ${PYTHON_IMAGE} AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_NO_CACHE=1
# Extras that fit a container (no `ui`: localhost-only; no `keyring`: no OS keyring in a container).
ARG EXTRAS="parquet avro s3 gcs azure query zstd xml excel http2 otel secrets-aws secrets-gcp secrets-azure"
WORKDIR /src
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN set -eux; \
    flags=""; for extra in $EXTRAS; do flags="$flags --extra $extra"; done; \
    uv export --locked --no-dev --no-emit-project $flags -o /tmp/requirements.txt; \
    uv venv /opt/due --python /usr/local/bin/python3; \
    uv pip install --python /opt/due/bin/python --require-hashes -r /tmp/requirements.txt; \
    uv build --wheel -o /tmp/dist; \
    uv pip install --python /opt/due/bin/python --no-deps /tmp/dist/*.whl; \
    /opt/due/bin/due --version

FROM ${PYTHON_IMAGE}
ARG VERSION=dev
LABEL org.opencontainers.image.title="DUE" \
      org.opencontainers.image.description="Declarative Universal Extractor: extract from any API into your data lake" \
      org.opencontainers.image.authors="Abhishek Manjunatha" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.source="https://github.com/abhishekmanjunatha/due" \
      org.opencontainers.image.version="${VERSION}"
RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin due
COPY --from=build /opt/due /opt/due
# HOME=/tmp: any uid can run the image (`--user "$(id -u):$(id -g)"` to own files in a mounted project),
# and DUE's state (~/.cache/due) and DuckDB (which needs a writable home for `due query`) work for all.
ENV PATH=/opt/due/bin:$PATH \
    HOME=/tmp \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
USER due
WORKDIR /project
ENTRYPOINT ["due"]
CMD ["--help"]
