"""Error taxonomy (LLD §6). M1 covers the configuration-side errors."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import IntEnum
from pathlib import Path
from typing import Literal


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
            f'  pipx inject due "due[{extra}]"   (or: pip install "due[{extra}]")'
        )
