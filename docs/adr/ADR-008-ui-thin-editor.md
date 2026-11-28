# ADR-008: UI is a thin YAML editor (Starlette + htmx)

**Status:** Accepted · 2026-11-27

## Context
v1 includes a no-code UI, but DUE must stay lightweight, and the UI must never become a second source of truth.

## Decision
- **`due ui` is an optional extra (`due-extractor[ui]`):** a Starlette app served by uvicorn on `127.0.0.1` (default port 8765).
- **Frontend: server-rendered HTML with htmx and Alpine.js,** vendored into the wheel. There's no Node toolchain, no build step and no CDN calls at runtime.
- **The UI reads and writes the same spec files.** It uses `ruamel.yaml` round-tripping, so hand-written comments and ordering survive UI edits. Every save is validated by the same pydantic models before anything is written.
- **Every UI action calls the same engine functions as the CLI:** probe, preview, doctor, plan, run and schedule. No logic exists only in the UI.
- **Security:**
  - The server binds to localhost only.
  - Every session gets a random token.
  - `Origin` and `Host` headers are checked.
  - Secrets are written as `${ENV}` references, or into the OS keyring through the `keyring` extra. They never go into the YAML in plain text.

## Consequences
- Anything built in the UI can be committed to git and run headless, unchanged.
- Design and branding are covered in [UI_WIREFRAMES.md](../design/UI_WIREFRAMES.md).
- A richer SPA can replace the frontend later without touching the engine.

## Implementation notes (M8, 2026-11-28)
- **Vendored assets:** htmx 2.0.4 (0BSD) and Alpine.js 3.14.9 (MIT), taken from the npm registry and checked against npm's sha512 integrity hashes. They're stored in `src/due/ui/static/vendor/` with their licence texts.
- **CSP:** `script-src 'self' 'unsafe-eval'`. Alpine's standard build evaluates expressions with `Function()`. There are no inline scripts, and templates never put server values inside Alpine expressions.
- **Session:** the token from the terminal URL becomes an HttpOnly, SameSite=Strict cookie. The `Host` and `Origin` checks are as decided above.
