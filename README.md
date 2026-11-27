# DUE
<sub>by Abhishek Manjunatha</sub>

**Declarative Universal Extractor.** Extract from any API and land it in your data lake, with no custom scripts. DUE handles REST, GraphQL, XML/SOAP, files and report APIs, plus auth, pagination, rate limits, retries, safe incremental loads and deduplication. Records land unchanged in local storage, S3, GCS or ADLS. It is EL only: transformation belongs downstream.

> **Status: Phase 3 in progress. M1 (Foundation) is done; M2 (HTTP core) is next.** Design approved, spec v1 frozen (2026-11-27). The plan and SDLC roadmap are in [docs/DUE_PLAN.md](docs/DUE_PLAN.md).

## Design (Phase 2 approved · spec v1 frozen)
- [High-level design](docs/design/HLD.md) · [Low-level design](docs/design/LLD.md) · [Spec v1 reference](docs/design/SPEC_V1.md)
- [UI wireframes](docs/design/UI_WIREFRAMES.md) · [Architecture decisions](docs/adr/README.md)
- [Sample connectors on real public APIs](connectors/)
- [Design review log and reviewer checklist](docs/design/REVIEW_LOG.md)

## What works today (milestone M1: Foundation)
- `due validate`: checks a project (every profile) or a single source file against spec v1: unknown keys with "did you mean", file and line, secrets syntax, templates, hooks, and stream references.
- `due config show [source[.stream]]`: every effective setting and the layer it came from (defaults, project, profile, source, stream, env).
- `due spec fields [path] [-m]`: every spec field tagged `*` mandatory, `* when …` conditional, or optional (with its default), plus type, rules and description. The same catalog generates the [field reference](docs/design/SPEC_V1_FIELDS.md) and `due spec schema` (JSON Schema for editor autocomplete).
- `params:`: declare each `${NAME}` placeholder (required/optional, type, pattern, allowed values, min/max, secret). `due validate --check-secrets` checks the real values without printing secrets.
- `due --version`
- All defaults live in [`src/due/defaults.yaml`](src/due/defaults.yaml) (ADR-011). Override project settings with `DUE__SECTION__KEY=value`.

**M2 (HTTP core) is built.** It's a resilient async client: every auth type (API key, bearer, basic, OAuth2 client credentials, login chains, Python hooks), token-bucket and adaptive rate limiting (Retry-After, X-RateLimit-*, body backoff), retries with jittered backoff, a circuit breaker, safety limits, ETag/Last-Modified requests, corporate CA bundles, mTLS, proxies and optional HTTP/2. Secrets are redacted from every error.

Pagination and sources (M3) and the lake sinks (M4) come next, towards release 0.1.

## Try it
```powershell
uv sync --group dev
uv run due validate connectors
uv run due config show usgs.earthquakes -C connectors -p cloud
uv run due spec fields source.auth --mandatory
```

## Develop
```powershell
uv run ruff format src tests tools; uv run ruff check src tests tools
uv run mypy src tools
uv run python tools/check_hardcoding.py
uv run pytest --cov
uv run pytest -m live          # real public APIs (httpbin chaos tests); nightly in CI
```
CI runs the same gates on Windows, macOS and Linux with Python 3.12 and 3.14 ([ci.yml](.github/workflows/ci.yml)).

## Layout
- `src/due/`: the package (`spec/` models, loader, merge, templating; `secrets/`; `cli/`)
- `connectors/`: example project on real public APIs (also the validation fixture)
- `tests/`: unit tests
- `tools/`: repo tooling (the hard-coding lint)
- `docs/`: plan, design and ADRs
- `legacy/`: the old bk-pipeline code and its history, kept locally for reference only and **git-ignored**
