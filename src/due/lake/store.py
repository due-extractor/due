"""Lake storage (ADR-005/006). Release 0.1 ships the local-filesystem backend; S3/GCS/ADLS arrive via
fsspec in M4 behind the same operations.

Conditional writes: a JSON object's *version* is the SHA-256 of its bytes. `put_if_absent` uses
O_EXCL; `put_if_match` re-reads, compares, then replaces atomically (temp file + os.replace).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path
from typing import Any

from due.errors import CommitConflict, ConfigError, Issue

ABSENT = ""  # version of a missing object


def lake_root(url: str, project_root: Path | None) -> Path:
    """Resolve a destination URL to a local root (0.1 supports file:// only)."""
    scheme, sep, rest = url.partition("://")
    if not sep or scheme != "file":
        raise ConfigError([Issue(f"destination '{url}': release 0.1 writes to local file:// lakes only; "
                                 "s3://, gs:// and abfs:// arrive in 0.3")])  # fmt: skip
    path = Path(rest)
    if not path.is_absolute() and project_root is not None:
        path = project_root / path
    return path.resolve()


def _version(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class LocalStore:
    """Atomic file operations rooted at the lake root."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def path(self, rel: str) -> Path:
        return self.root / rel

    def exists(self, rel: str) -> bool:
        return self.path(rel).exists()

    def read_json(self, rel: str) -> tuple[Any, str]:
        p = self.path(rel)
        try:
            data = p.read_bytes()
        except FileNotFoundError:
            return None, ABSENT
        return json.loads(data), _version(data)

    def _atomic_write(self, p: Path, data: bytes) -> None:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
        tmp.write_bytes(data)
        tmp.replace(p)

    def write_json(self, rel: str, obj: Any) -> str:
        data = _dumps(obj)
        self._atomic_write(self.path(rel), data)
        return _version(data)

    def put_if_absent(self, rel: str, obj: Any) -> str:
        p = self.path(rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        data = _dumps(obj)
        try:
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        except FileExistsError as exc:
            raise CommitConflict(f"{rel} already exists") from exc
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        return _version(data)

    def put_if_match(self, rel: str, obj: Any, version: str) -> str:
        _, current = self.read_json(rel)
        if current != version:
            raise CommitConflict(f"{rel} changed concurrently since it was read; nothing was committed")
        data = _dumps(obj)
        self._atomic_write(self.path(rel), data)
        return _version(data)

    def delete(self, rel: str) -> None:
        self.path(rel).unlink(missing_ok=True)

    def move(self, src: str, dst: str) -> None:
        """Rename a file or directory (atomic on one filesystem): the local `publish`."""
        target = self.path(dst)
        target.parent.mkdir(parents=True, exist_ok=True)
        self.path(src).replace(target)

    def remove_tree(self, rel: str) -> None:
        shutil.rmtree(self.path(rel), ignore_errors=True)

    def list_dir(self, rel: str) -> list[str]:
        p = self.path(rel)
        return sorted(c.name for c in p.iterdir()) if p.is_dir() else []


_JSON_INDENT = 2  # due: allow-literal — formatting of metadata files


def _dumps(obj: Any) -> bytes:
    return json.dumps(obj, indent=_JSON_INDENT, sort_keys=True, default=str).encode("utf-8")
