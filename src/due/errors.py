"""Error taxonomy (LLD §6). M1 covers the configuration-side errors."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path
from typing import Literal

from due._brand import DIST


class ExitCode(IntEnum):
    """Process exit codes (HLD §4). These are protocol facts of the CLI contract."""

    OK = 0
    FAILED = 1  # due: allow-literal — CLI contract
    CONFIG = 2  # due: allow-literal — CLI contract
    LIMIT = 3  # due: allow-literal — CLI contract


Severity = Literal["error", "warning"]


@dataclass(frozen=True)
class Issue:
    """One validation finding, pointing at a file, a key path and (when known) a line."""

    message: str
    file: Path | None = None
    path: tuple[str | int, ...] = ()
    line: int | None = None
    severity: Severity = "error"

    @property
    def dotted(self) -> str:
        out = ""
        for part in self.path:
            out += f"[{part}]" if isinstance(part, int) else (f".{part}" if out else str(part))
        return out

    def render(self) -> str:
        where = str(self.file) if self.file else "<config>"
        if self.line:
            where += f":{self.line}"
        loc = f"  {self.dotted}" if self.path else ""
        return f"{where}{loc}  {self.message}"


class DueError(Exception):
    """Base class for all DUE errors."""


@dataclass
class ConfigError(DueError):
    """One or more configuration problems; raised before any work starts (exit code 2)."""

    issues: list[Issue] = field(default_factory=list)

    def __post_init__(self) -> None:
        super().__init__(self.summary())

    @property
    def errors(self) -> list[Issue]:
        return [i for i in self.issues if i.severity == "error"]

    def summary(self) -> str:
        lines = [i.render() for i in self.issues]
        return "\n".join(lines) if lines else "configuration error"


class SecretError(DueError):
    """A `${…}` reference could not be resolved."""


class MissingExtra(DueError):
    """A feature needs an optional extra that is not installed."""

    def __init__(self, extra: str, feature: str) -> None:
        self.extra = extra
        self.feature = feature
        super().__init__(
            f"{feature} needs the optional extra '{extra}'. Install it with:\n"
            f'  pipx inject {DIST} "{DIST}[{extra}]"   (or: pip install "{DIST}[{extra}]")'
        )


# ---------------------------------------------------------------- HTTP (M2)


@dataclass(frozen=True)
class RequestSummary:
    """Redacted description of a request, safe for logs and error messages."""

    method: str
    url: str
    status: int | None = None

    def __str__(self) -> str:
        return f"{self.method} {self.url}" + (f" → {self.status}" if self.status is not None else "")


class HttpError(DueError):
    """Base for HTTP failures; always carries a redacted request summary."""

    def __init__(self, message: str, request: RequestSummary | None = None, attempts: int = 1) -> None:
        self.request = request
        self.attempts = attempts
        where = f" [{request}]" if request else ""
        super().__init__(f"{message}{where}")


class TransientHTTPError(HttpError):
    """Retryable failure (timeout, connection, 408/429/5xx) that exhausted its retries."""


class RateLimitedError(HttpError):
    """The server asked to wait longer than DUE ever waits (`internal.http.retry_after_max`).

    Not retried: waiting the capped time and asking again cannot succeed, and would only keep a
    scheduled run busy for hours. The message says when to try again."""

    def __init__(
        self, message: str, request: RequestSummary | None = None, attempts: int = 1, wait: float = 0.0
    ) -> None:
        super().__init__(message, request, attempts)
        self.wait = wait


class ClientHTTPError(HttpError):
    """Non-retryable 4xx response."""


class AuthError(HttpError):
    """401/403 that persisted after one credential refresh."""


class CircuitOpenError(HttpError):
    """The host's circuit breaker is open; requests fail fast until the cooldown ends."""


class LimitExceeded(DueError):
    """A safety limit (max_requests, max_pages, max_records, max_runtime) was reached (exit 3)."""

    def __init__(self, limit: str, value: object) -> None:
        self.limit = limit
        self.value = value
        super().__init__(f"safety limit reached: {limit} = {value}; stopping cleanly without committing")


class HookError(DueError):
    """A user hook could not be loaded or raised an error."""


# ---------------------------------------------------------------- extraction (M3)


class DecodeError(DueError):
    """A response body could not be decoded or the record selector failed."""


class PaginationLoop(DueError):
    """The API repeated a page, cursor or URL: stopping instead of looping forever (legacy D2)."""


class SourceError(DueError):
    """A source-level failure (e.g. GraphQL errors, a report that failed or timed out)."""


# ---------------------------------------------------------------- lake / run (0.1)


class LockHeld(DueError):
    """Another run holds this stream's lock (mode: skip) or it was not released in time (mode: wait)."""


class StorageError(DueError):
    """The lake's storage backend could not be opened or used (credentials, bucket, network)."""


class CommitConflict(DueError):
    """A conditional write lost a race: another writer committed first. Nothing was committed here."""
