# ADR-001: Declarative spec with layered escape hatches

**Status:** Accepted · 2026-11-27

## Context
Custom scripts exist because every API has quirks. A purely declarative tool hits a wall on the first odd API, so users go back to scripts. A code-first tool, on the other hand, *is* a script with extra steps.

## Decision
- **The spec is the product.** Each source is one YAML file (`spec_version: 1`). It is the single source of truth for the UI, the CLI and the Python API.
- **Pydantic v2 models define the spec.** The JSON Schema (`due-spec-v1.schema.json`) is *generated* from those models, so the validator, the editor autocomplete and the docs can never drift apart.
- **Four customization levels**, each one used only when the level before it isn't enough:
  1. UI or wizard
  2. YAML
  3. Expressions: Jinja2 in a sandbox, `{{ … }}`
  4. Python hooks: `hook: hooks.mycorp:sign`, only for *reading* an API (auth, paginate, parse). There are no transform hooks, because DUE is EL only (Change 5).
- **Two separate interpolation syntaxes:**
  - `${…}` resolves **secrets and environment variables** once, at load time. The values are marked secret, redacted in logs, and never passed through Jinja.
  - `{{ … }}` is for **runtime expressions**: window, state, page, parent record, matrix value, step outputs.
- **Hooks run user code** with the same privileges as DUE. They are loaded only from the project folder (or installed plugins) and never from a URL.

## Consequences
- Most APIs need no Python at all, and the unusual ones need a few lines instead of a whole script.
- The schema is versioned. Breaking changes need `due migrate`, and from 1.0 they are not allowed within a major version.
- The plugin entry-point group `due.plugins` is designed now but kept undocumented until after 1.0.
