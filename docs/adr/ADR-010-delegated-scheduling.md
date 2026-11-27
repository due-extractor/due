# ADR-010: Scheduling delegated to the OS or orchestrators

**Status:** Accepted · 2026-11-27

## Context
A built-in scheduler daemon needs a process that is always running, plus its own persistence and crash recovery. That conflicts with "lightweight".

## Decision
- **`due schedule add <target> --cron "<expr>" [--profile prod]`** registers with the OS:
  - **Windows:** Task Scheduler through `schtasks.exe`, with an XML task definition.
  - **Linux and macOS:** a managed block in the user's crontab, delimited by `# >>> due:<project>:<target>` markers.
- `due schedule list` and `due schedule remove` manage only the entries DUE created.
- **`due schedule export --to github-actions|airflow|cloud-scheduler|eventbridge`** writes a ready-to-commit template that calls `due run`.
- **Overlap safety comes from run locking** (ADR-006), not from the scheduler.
- The UI's "Schedule" screen calls the same functions.

## Consequences
- There's nothing to keep running, and missed-run handling belongs to the host scheduler.
- `due serve`, a built-in daemon, remains a v2 candidate.
