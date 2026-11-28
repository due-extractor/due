"""Part-file writer (ADR-003): NDJSON with optional gzip, rolling over by records or bytes.

Release 0.1 writes NDJSON. CSV, Parquet and Avro writers arrive in M4 behind the same interface.
"""

from __future__ import annotations

import gzip
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

from due.errors import ConfigError, Issue, MissingExtra
from due.sources import dumps_record
from due.spec import models as m
from due.spec.loader import builtin_defaults


@dataclass(frozen=True)
class PartInfo:
    name: str
    rows: int
    bytes: int  # uncompressed payload bytes
    sha256: str  # of the file as written


def _check_format(dest: m.Destination) -> None:
    if dest.format != "ndjson":
        raise ConfigError(
            [Issue(f"destination format '{dest.format}' arrives in 0.3; release 0.1 writes ndjson")]
        )
    if dest.compression == "zstd":
        try:
            import zstandard  # noqa: F401
        except ImportError as exc:
            raise MissingExtra("zstd", "zstd compression") from exc
        raise ConfigError([Issue("zstd output arrives in 0.3; use compression: gzip or none for now")])


@dataclass
class PartWriter:
    directory: Path
    destination: m.Destination
    parts: list[PartInfo] = field(default_factory=list)
    _fh: Any = None  # GzipFile or the raw file
    _raw: IO[bytes] | None = None
    _rows: int = 0
    _bytes: int = 0
    _name: str = ""

    def __post_init__(self) -> None:
        _check_format(self.destination)
        self.directory.mkdir(parents=True, exist_ok=True)
        self._digits = int(builtin_defaults()["internal"]["lake"]["part_digits"])

    @property
    def extension(self) -> str:
        return ".ndjson.gz" if self.destination.compression == "gzip" else ".ndjson"

    def _open(self) -> None:
        self._name = f"part-{len(self.parts):0{self._digits}d}{self.extension}"
        self._raw = (self.directory / self._name).open("wb")
        self._fh = (
            gzip.GzipFile(fileobj=self._raw, mode="wb")
            if self.destination.compression == "gzip"
            else self._raw
        )
        self._rows = self._bytes = 0

    def write(self, record: Mapping[str, Any]) -> None:
        if self._fh is None:
            self._open()
        assert self._fh is not None
        line = (dumps_record(record) + "\n").encode("utf-8")
        self._fh.write(line)
        self._rows += 1
        self._bytes += len(line)
        if self._rows >= self.destination.part_max_records or self._bytes >= self.destination.part_max_bytes:
            self._close_part()

    def _close_part(self) -> None:
        if self._fh is None:
            return
        if self._fh is not self._raw:
            self._fh.close()
        assert self._raw is not None
        self._raw.close()
        path = self.directory / self._name
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        self.parts.append(PartInfo(self._name, self._rows, self._bytes, digest))
        self._fh = self._raw = None

    def close(self) -> list[PartInfo]:
        self._close_part()
        return self.parts

    @property
    def rows(self) -> int:
        return sum(p.rows for p in self.parts) + self._rows
