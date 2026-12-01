# Architecture Decision Records

| ADR | Title | Status |
|---|---|---|
| [001](ADR-001-declarative-spec.md) | Declarative spec with layered escape hatches | Accepted |
| [002](ADR-002-commit-protocol.md) | Commit protocol, windows and `_current` pointers | Accepted |
| [003](ADR-003-streaming.md) | Streaming pipeline with bounded part files | Accepted |
| [004](ADR-004-async-io.md) | Async I/O instead of threads | Accepted |
| [005](ADR-005-fsspec-storage.md) | fsspec as the single storage layer | Accepted |
| [006](ADR-006-state-in-lake.md) | State, locks and manifests live in the lake | Accepted |
| [007](ADR-007-immutable-raw-zone.md) | Immutable raw zone | Accepted |
| [008](ADR-008-ui-thin-editor.md) | UI is a thin YAML editor (Starlette + htmx) | Accepted |
| [009](ADR-009-small-core-extras.md) | Small core, optional extras | Accepted |
| [010](ADR-010-delegated-scheduling.md) | Scheduling delegated to the OS or orchestrators | Accepted |
| [011](ADR-011-no-hardcoding.md) | No hard-coded behaviour; one defaults file | Accepted |
| [012](ADR-012-resource-aware-execution.md) | Resource-aware execution: cost history, memory budget, shared API limits | Accepted (extends 003, 010) |

Format: Context → Decision → Consequences. Change an accepted ADR by adding a new ADR that supersedes it.
