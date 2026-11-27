# ADR-011: No hard-coded behaviour

**Status:** Accepted · 2026-11-27 · Implements NFR9

## Context
Custom scripts rot because values are buried in code: URLs, timeouts, page sizes, retry counts, paths. DUE must be dynamic and configurable end to end.

## Decision
- **Every behaviour is driven by the spec or settings.** Defaults exist, but they live in **one** file, `src/due/defaults.yaml`, which is documented and versioned with the package. It is the lowest layer of the settings precedence.
- **Code accesses settings only through the typed `Settings` model,** never through literals.
- **`due config show --effective`** shows every effective value and which layer it came from.
- **Connectors follow the same rule.** Secrets only as `${…}`, and environment-specific values in profiles. `due validate` rejects literal secrets.
- **Permitted exceptions** (where hard-coding is *required*):
  - protocol facts: HTTP status semantics, RFC 5988 Link parsing, file-format magic bytes, and the SOAP envelope namespaces defined by the standard
  - the branding byline in `_brand.py`
  - the `_due_` default metadata prefix *name*, which is itself overridable
- **Enforcement:** a CI lint step scans `src/due/**` for numeric literals in timing, size or limit contexts and for URL or path literals, outside an explicit allow-list. Code review checks new exceptions.

## Consequences
- Any behaviour can be tuned per project, profile, source or stream without a release.
- The settings surface is larger. `due config show` and the docs make it discoverable.
