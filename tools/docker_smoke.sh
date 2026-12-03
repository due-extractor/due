#!/usr/bin/env bash
# Smoke test of a built DUE image, as a user would run it (CI: .github/workflows/docker.yml).
#   tools/docker_smoke.sh due:ci
# Runs as the caller's uid on a mounted project folder: init from a public API, validate, run to Parquet,
# a second run (replaces the window), query; then checks the container memory limit becomes the budget.
set -euo pipefail
IMAGE="${1:?usage: tools/docker_smoke.sh <image>}"
URL="${DUE_SMOKE_URL:-https://dummyjson.com/users?limit=30&skip=0}"
STREAM="${DUE_SMOKE_STREAM:-dummyjson.users}"
VIEW="${STREAM/./__}__latest"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
run() { docker run --rm --user "$(id -u):$(id -g)" -v "$work:/project" "$IMAGE" "$@"; }

echo "== version and user"
docker run --rm "$IMAGE" --version
[ "$(docker run --rm --entrypoint id "$IMAGE" -u)" != "0" ] || { echo "image runs as root"; exit 1; }

echo "== extras"
docker run --rm --entrypoint python "$IMAGE" -c "import pyarrow, fastavro, s3fs, gcsfs, adlfs, duckdb, zstandard, \
lxml, openpyxl, h2, opentelemetry.sdk, boto3, google.cloud.secretmanager, azure.keyvault.secrets; print('extras ok')"

echo "== init, validate, run (Parquet) twice, query"
run init demo --from-url "$URL"
sed -i.bak "s/format: ndjson, compression: gzip/format: parquet, compression: zstd/" "$work/demo/due_project.yaml"
run validate demo
run run -C demo
run run -C demo
ls "$work"/demo/lake/*/*/data/*/*/*/*.parquet >/dev/null
n="$(run query "SELECT count(*) - count(DISTINCT id) AS dup FROM $VIEW" -C demo --format csv | tail -1 | tr -d '\r')"
[ "$n" = "0" ] || { echo "duplicates after a rerun: $n"; exit 1; }
[ "$(find "$work/demo" -not -user "$(id -u)" | wc -l)" = "0" ] || { echo "files not owned by the caller"; exit 1; }

echo "== container memory limit becomes the budget"
# Capture first: `docker run … | grep -q` lets grep exit at the first match, and with pipefail the broken
# pipe on docker's side failed this check even when the line was there (CI, 2026-12-03).
out="$(docker run --rm --memory 300m --user "$(id -u):$(id -g)" -v "$work:/project" "$IMAGE" run -C demo)"
grep -q "of 300 MB budget (container limit" <<<"$out" || { echo "memory limit not detected"; exit 1; }

echo "smoke test passed: $IMAGE"
