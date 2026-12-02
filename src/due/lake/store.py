"""Lake storage (ADR-005/006): one interface, two backends.

* `LocalStore`  — file:// lakes. Conditional create uses O_EXCL; replacements are atomic renames.
* `FsspecStore` — s3://, gs://, abfs://, memory:// via fsspec (extras: s3, gcs, azure).

A JSON object's *version* is the SHA-256 of its bytes. `put_if_match` re-reads and compares before
writing. `put_if_absent` (the lease lock, manifests) is a native conditional create on every object
store: fsspec's `mode="create"` (S3 `If-None-Match: *`, GCS `ifGenerationMatch=0`, Azure Blob
`If-None-Match: *`), so of several writers racing for one object exactly one wins. The per-stream lease
lock (ADR-006) serialises writers, so the compare-then-write window of `put_if_match` is never contended
by DUE itself; native conditional updates on every backend are tracked for a later release.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import threading
from abc import ABC, abstractmethod
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from due.errors import CommitConflict, ConfigError, Issue, MissingExtra, StorageError

ABSENT = ""  # version of a missing object
_JSON_INDENT = 2  # due: allow-literal — formatting of metadata files
_EXTRAS = {"s3": "s3", "gs": "gcs", "gcs": "gcs", "abfs": "azure", "abfss": "azure", "az": "azure"}


def _version(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _dumps(obj: Any) -> bytes:
    return json.dumps(obj, indent=_JSON_INDENT, sort_keys=True, default=str).encode("utf-8")


class Store(ABC):
    """Lake operations used by the commit protocol, locks, state and readers. Paths are relative."""

    url: str

    # -- bytes -------------------------------------------------------------
    @abstractmethod
    def read_bytes(self, rel: str) -> bytes | None: ...

    @abstractmethod
    def write_bytes(self, rel: str, data: bytes) -> None: ...

    @abstractmethod
    def create_exclusive(self, rel: str, data: bytes) -> None:
        """Create `rel` only if it does not exist; raise CommitConflict otherwise."""

    @abstractmethod
    def exists(self, rel: str) -> bool: ...

    @abstractmethod
    def delete(self, rel: str) -> None: ...

    @abstractmethod
    def list_files(self, prefix: str) -> list[str]:
        """All files under `prefix`, recursively, as paths relative to the lake root (sorted)."""

    @abstractmethod
    def list_dir(self, prefix: str) -> list[str]:
        """Immediate child names (files and folders) of `prefix`."""

    @abstractmethod
    def upload(self, local: Path, rel: str) -> None:
        """Move/copy a local file into the lake (the local file may be consumed)."""

    def move_tree(self, src: str, dst: str) -> None:
        """Publish: move every file under `src` to the same relative place under `dst`."""
        for path in self.list_files(src):
            data = self.read_bytes(path)
            if data is not None:
                self.write_bytes(dst + path[len(src) :], data)
                self.delete(path)

    def remove_tree(self, prefix: str) -> None:
        for path in self.list_files(prefix):
            self.delete(path)

    # -- JSON with versions -------------------------------------------------
    def read_json(self, rel: str) -> tuple[Any, str]:
        data = self.read_bytes(rel)
        if data is None:
            return None, ABSENT
        return json.loads(data), _version(data)

    def write_json(self, rel: str, obj: Any) -> str:
        data = _dumps(obj)
        self.write_bytes(rel, data)
        return _version(data)

    def put_if_absent(self, rel: str, obj: Any) -> str:
        data = _dumps(obj)
        self.create_exclusive(rel, data)
        return _version(data)

    def put_if_match(self, rel: str, obj: Any, version: str) -> str:
        _, current = self.read_json(rel)
        if current != version:
            raise CommitConflict(f"{rel} changed concurrently since it was read; nothing was committed")
        return self.write_json(rel, obj)

    def describe(self, rel: str = "") -> str:
        return f"{self.url.rstrip('/')}/{rel}" if rel else self.url


class LocalStore(Store):
    def __init__(self, root: Path) -> None:
        self.root = root
        self.url = root.as_uri()

    def path(self, rel: str) -> Path:
        return self.root / rel

    def read_bytes(self, rel: str) -> bytes | None:
        try:
            return self.path(rel).read_bytes()
        except FileNotFoundError:
            return None

    def write_bytes(self, rel: str, data: bytes) -> None:
        p = self.path(rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f".{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_bytes(data)
        tmp.replace(p)

    def create_exclusive(self, rel: str, data: bytes) -> None:
        p = self.path(rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        except FileExistsError as exc:
            raise CommitConflict(f"{rel} already exists") from exc
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)

    def exists(self, rel: str) -> bool:
        return self.path(rel).exists()

    def delete(self, rel: str) -> None:
        self.path(rel).unlink(missing_ok=True)

    def list_files(self, prefix: str) -> list[str]:
        base = self.path(prefix)
        if base.is_file():
            return [prefix]
        if not base.is_dir():
            return []
        return sorted(p.relative_to(self.root).as_posix() for p in base.rglob("*") if p.is_file())

    def list_dir(self, prefix: str) -> list[str]:
        p = self.path(prefix)
        return sorted(c.name for c in p.iterdir()) if p.is_dir() else []

    def upload(self, local: Path, rel: str) -> None:
        target = self.path(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(local), target)

    def move_tree(self, src: str, dst: str) -> None:
        """A directory rename: atomic on one filesystem."""
        source = self.path(src)
        if not source.exists():
            return
        target = self.path(dst)
        target.parent.mkdir(parents=True, exist_ok=True)
        source.replace(target)

    def remove_tree(self, prefix: str) -> None:
        shutil.rmtree(self.path(prefix), ignore_errors=True)


class FsspecStore(Store):
    """Object-store backend. Publishing is copy + delete per file (server-side where supported)."""

    _memory_lock = threading.Lock()

    def __init__(self, url: str, storage_options: Mapping[str, Any] | None = None) -> None:
        import fsspec

        protocol = url.split("://", 1)[0]
        try:
            self.fs = fsspec.filesystem(protocol, **dict(storage_options or {}))
        except ImportError as exc:
            extra = _EXTRAS.get(protocol, protocol)
            raise MissingExtra(extra, f"{protocol}:// lakes") from exc
        except Exception as exc:  # backend-specific: bad credentials, unknown options, ...
            raise StorageError(f"could not open the {protocol}:// lake: {exc}") from exc
        self.protocol = protocol
        self.url = url.rstrip("/")
        self.base = url.split("://", 1)[1].rstrip("/")

    def _p(self, rel: str) -> str:
        return f"{self.base}/{rel}".rstrip("/") if rel else self.base

    def _rel(self, full: str) -> str:
        full = full.split("://", 1)[-1].lstrip("/")
        base = self.base.lstrip("/")
        return full[len(base) :].lstrip("/") if full.startswith(base) else full

    def read_bytes(self, rel: str) -> bytes | None:
        try:
            return bytes(self.fs.cat_file(self._p(rel)))
        except FileNotFoundError:
            return None

    def write_bytes(self, rel: str, data: bytes) -> None:
        self.fs.pipe_file(self._p(rel), data)

    def create_exclusive(self, rel: str, data: bytes) -> None:
        path = self._p(rel)
        # A server-side conditional create (see the module docstring); an exists-check followed by a write
        # is not atomic across processes: on real ADLS, up to 8 of 8 racing processes all "won" the lock.
        lock = self._memory_lock if self.protocol == "memory" else contextlib.nullcontext()
        try:
            with lock:
                self.fs.pipe_file(path, data, mode="create")
        except FileExistsError as exc:
            raise CommitConflict(f"{rel} already exists") from exc
        except OSError as exc:  # older s3fs/botocore surface 412 PreconditionFailed as a plain OSError
            if "PreconditionFailed" in str(exc) or "412" in str(exc):
                raise CommitConflict(f"{rel} already exists") from exc
            raise

    def exists(self, rel: str) -> bool:
        return bool(self.fs.exists(self._p(rel)))

    def delete(self, rel: str) -> None:
        with contextlib.suppress(FileNotFoundError):
            self.fs.rm_file(self._p(rel))

    def list_files(self, prefix: str) -> list[str]:
        path = self._p(prefix)
        try:
            if self.fs.isfile(path):
                return [prefix]
            found = self.fs.find(path)
        except FileNotFoundError:
            return []
        return sorted(self._rel(f) for f in found)

    def list_dir(self, prefix: str) -> list[str]:
        try:
            entries = self.fs.ls(self._p(prefix), detail=False)
        except FileNotFoundError:
            return []
        return sorted({str(e).rstrip("/").rsplit("/", 1)[-1] for e in entries})

    def upload(self, local: Path, rel: str) -> None:
        self.fs.put_file(str(local), self._p(rel))
        local.unlink(missing_ok=True)

    def move_tree(self, src: str, dst: str) -> None:
        for path in self.list_files(src):
            target = dst + path[len(src) :]
            self.fs.copy(self._p(path), self._p(target))  # server-side copy on S3/GCS/ADLS
            self.delete(path)
        self._remove_dirs(src)

    def remove_tree(self, prefix: str) -> None:
        self._remove_dirs(prefix)

    def _remove_dirs(self, prefix: str) -> None:
        """Remove a tree, folders included. Stores with real folders (ADLS Gen2 with a hierarchical
        namespace) keep emptied folders when only the files are deleted; left behind under
        `_due/staging`, they looked like crashed attempts to every later run."""
        with contextlib.suppress(FileNotFoundError):
            self.fs.rm(self._p(prefix), recursive=True)
        self.fs.invalidate_cache()


def open_store(
    url: str, project_root: Path | None, storage_options: Mapping[str, Any] | None = None
) -> Store:
    scheme, sep, rest = url.partition("://")
    if not sep:
        raise ConfigError([Issue(f"destination url '{url}' needs a scheme like file:// or s3://")])
    if scheme == "file":
        path = Path(rest)
        if not path.is_absolute() and project_root is not None:
            path = project_root / path
        return LocalStore(path.resolve())
    return FsspecStore(url, storage_options)


def lake_root(url: str, project_root: Path | None) -> Path:
    """Local root for file:// lakes (kept for callers that need a filesystem path)."""
    store = open_store(url, project_root)
    if not isinstance(store, LocalStore):
        raise ConfigError([Issue(f"'{url}' is not a local lake")])
    return store.root
