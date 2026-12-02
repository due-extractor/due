# The local UI

`due ui` is a local web interface for building sources without writing YAML, and for running and checking them. It needs the `ui` extra.

```console
due ui -C my-lake
```

It serves one project on `127.0.0.1` (port 8765 by default) and opens your browser with a one-time sign-in token printed in the terminal. It refuses to listen on anything but a loopback address: it's a personal tool, not a server to share.

## What it does

- **New-source wizard.** Paste a URL or a curl command, or import OpenAPI, Postman or a HAR file. The wizard walks through connection, auth, request, records, keys, integrity, schedule and review, with a live preview and `due doctor` checks at each step.
- **Source editor.** Edit an existing source with the same forms; every save is validated.
- **Run now,** with live progress, then the run's report.
- **Run history** and reports.
- **Schedules:** add and remove the cron or Task Scheduler entries for this project.
- **Settings:** project settings in `due_project.yaml`. A change that doesn't validate is rolled back and its problems shown.

## The YAML stays the source of truth

The UI is a thin editor over the same files (ADR-008). It saves plain YAML in `sources/`, keeping your comments and formatting, and validates it exactly as `due validate` does. You can switch between the UI and a text editor at any time, and review the UI's changes in Git like any other.

Secrets typed into the UI are never written to YAML: they go to the OS keyring (with the `keyring` extra) or to the project's git-ignored `.env`, and the YAML gets a `${…}` reference.

## Not in the UI yet

The wizard offers no auth, API key, bearer and basic auth. OAuth2, login chains and hooks are configured in YAML; the UI then shows and runs those sources normally.
