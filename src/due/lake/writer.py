"""Part-file writers (ADR-003): NDJSON, CSV, Parquet, Avro with rollover by records or bytes.

Every part is first buffered as NDJSON in a local temp folder (memory stays flat), then finalised
in the target format when it rolls over. CSV gets a header that is the union of the part's fields;
Parquet keeps nested data as native structs/lists; Avro stores nested values as JSON strings.
Fields whose type cannot be reconciled within one part are written as strings and listed in
`PartInfo.coercions` (and so in the manifest).
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import sys
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

from due.errors import ConfigError, Issue, MissingExtra
from due.sources import dumps_record
from due.spec import models as m
from due.spec.loader import builtin_defaults
from due.units import parse_size


@dataclass(frozen=True)
class PartInfo:
    name: str
    rows: int
    bytes: int  # uncompressed NDJSON payload bytes
    sha256: str  # of the final file
    coercions: tuple[str, ...] = ()


OnPart = Callable[[PartInfo, Path], None]

_EXT = {"ndjson": ".ndjson", "csv": ".csv", "parquet": ".parquet", "avro": ".avro"}
_STREAM_COMPRESSION = {"none": "", "gzip": ".gz", "zstd": ".zst"}
_AVRO_ZSTD = "compression.zstd" if "compression" in sys.stdlib_module_names else "backports.zstd"
_COPY_BUFFER = 1 << 20  # due: allow-literal — 1 MiB copy buffer


def check_destination(dest: m.Destination) -> None:
    """Fail before any request when the format/compression combination cannot be written."""
    if dest.format in ("ndjson", "csv") and dest.compression == "snappy":
        raise ConfigError([Issue("snappy compression applies to parquet and avro only")])
    needs = {"parquet": ("pyarrow", "parquet"), "avro": ("fastavro", "avro")}
    if dest.format in needs:
        module, extra = needs[dest.format]
        _require(module, extra, f"{dest.format} output")
    if dest.compression == "zstd" and dest.format in ("ndjson", "csv"):
        _require("zstandard", "zstd", "zstd compression")
    if dest.compression == "zstd" and dest.format == "avro":
        # fastavro uses the stdlib `compression.zstd` (Python 3.14+) or `backports.zstd` before that
        _require(_AVRO_ZSTD, "zstd", "zstd-compressed avro")
    if dest.compression == "snappy" and dest.format == "avro":
        _require("cramjam", "avro", "snappy-compressed avro")


def _require(module: str, extra: str, feature: str) -> None:
    import importlib.util

    try:
        found = importlib.util.find_spec(module) is not None
    except ModuleNotFoundError:  # a dotted name whose parent package is missing
        found = False
    if not found:
        raise MissingExtra(extra, feature)


def extension(dest: m.Destination) -> str:
    ext = _EXT[dest.format]
    if dest.format in ("ndjson", "csv"):
        return ext + _STREAM_COMPRESSION.get(dest.compression, "")
    return ext


@dataclass
class PartWriter:
    directory: Path
    destination: m.Destination
    on_part: OnPart | None = None
    parts: list[PartInfo] = field(default_factory=list)
    row_group_bytes: int | None = None
    convert_batch_rows: int | None = None
    """Rows converted to Arrow at a time (from the memory budget; reference value when unset)."""
    """Parquet row-group budget in Arrow bytes (the project's `engine.parquet_row_group_bytes`)."""
    _buf: IO[bytes] | None = None
    _rows: int = 0
    _bytes: int = 0

    def __post_init__(self) -> None:
        check_destination(self.destination)
        self.directory.mkdir(parents=True, exist_ok=True)
        self._digits = int(builtin_defaults()["internal"]["lake"]["part_digits"])

    @property
    def _buffer_path(self) -> Path:
        return self.directory / f".part-{len(self.parts):0{self._digits}d}.buffer.ndjson"

    def write(self, record: Mapping[str, Any]) -> None:
        if self._buf is None:
            self._buf = self._buffer_path.open("wb")
            self._rows = self._bytes = 0
        line = (dumps_record(record) + "\n").encode("utf-8")
        self._buf.write(line)
        self._rows += 1
        self._bytes += len(line)
        dest = self.destination
        if self._rows >= dest.part_max_records or self._bytes >= dest.part_max_bytes:
            self._close_part()

    def _close_part(self) -> None:
        if self._buf is None:
            return
        self._buf.close()
        self._buf = None
        buffer = self._buffer_path
        name = f"part-{len(self.parts):0{self._digits}d}{extension(self.destination)}"
        target = self.directory / name
        coercions = _finalise(buffer, target, self.destination, self.row_group_bytes, self.convert_batch_rows)
        buffer.unlink(missing_ok=True)
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
        info = PartInfo(name, self._rows, self._bytes, digest, tuple(coercions))
        self.parts.append(info)
        if self.on_part is not None:
            self.on_part(info, target)

    def close(self) -> list[PartInfo]:
        self._close_part()
        return self.parts

    @property
    def rows(self) -> int:
        return sum(p.rows for p in self.parts) + self._rows


# ---------------------------------------------------------------- finalisers


def _lines(path: Path) -> Iterator[dict[str, Any]]:
    with path.open("rb") as fh:
        for line in fh:
            if line.strip():
                yield json.loads(line)


def _open_compressed(path: Path, compression: str) -> Any:  # a binary file-like object
    if compression == "gzip":
        return gzip.GzipFile(filename=path, mode="wb")  # caller closes it (used in `with`)
    if compression == "zstd":
        import zstandard

        writer: IO[bytes] = zstandard.ZstdCompressor().stream_writer(path.open("wb"))
        return writer
    return path.open("wb")


def _finalise(
    buffer: Path,
    target: Path,
    dest: m.Destination,
    group_bytes: int | None = None,
    batch_rows: int | None = None,
) -> list[str]:
    if dest.format == "ndjson":
        with buffer.open("rb") as src, _open_compressed(target, dest.compression) as out:
            while chunk := src.read(_COPY_BUFFER):
                out.write(chunk)
        return []
    if dest.format == "csv":
        return _to_csv(buffer, target, dest)
    if dest.format == "parquet":
        return _to_parquet(buffer, target, dest, group_bytes, batch_rows)
    return _to_avro(buffer, target, dest)


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, dict | list):
        return json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _to_csv(buffer: Path, target: Path, dest: m.Destination) -> list[str]:
    header: dict[str, None] = {}
    nested: set[str] = set()
    for row in _lines(buffer):  # pass 1: union of fields (first-seen order) and nested columns
        header.update(dict.fromkeys(row))
        nested |= {k for k, v in row.items() if isinstance(v, dict | list)}
    with _open_compressed(target, dest.compression) as raw:
        text = io.TextIOWrapper(raw, encoding="utf-8", newline="")
        writer = csv.writer(text)
        writer.writerow(header)
        for row in _lines(buffer):  # pass 2
            writer.writerow([_cell(row.get(col)) for col in header])
        text.flush()
        text.detach()
    return [f"{c}: nested value JSON-encoded (csv)" for c in sorted(nested)]


def _kind(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "array"
    return "string"


def _field_kinds(rows: Iterable[dict[str, Any]]) -> dict[str, set[str]]:
    kinds: dict[str, set[str]] = {}
    for row in rows:
        for key, value in row.items():
            kinds.setdefault(key, set()).add(_kind(value))
    return kinds


def _compatible(kinds: set[str]) -> bool:
    real = kinds - {"null"}
    return len(real) <= 1 or real == {"int", "float"}


def _stringify(rows: list[dict[str, Any]], fields: set[str]) -> list[dict[str, Any]]:
    if not fields:
        return rows  # nothing to convert: no copy
    return [{k: (_cell(v) if k in fields and v is not None else v) for k, v in row.items()} for row in rows]


def _reference(name: str) -> int:
    ref = builtin_defaults()["internal"]["resources"]["reference"][name]
    return parse_size(ref) if isinstance(ref, str) else int(ref)


def _batches(path: Path, size: int | None = None) -> Iterator[list[dict[str, Any]]]:
    """The buffered part in slices of `internal.lake.convert_batch_rows`, so memory stays bounded."""
    size = size or _reference("convert_batch_rows")
    batch: list[dict[str, Any]] = []
    for row in _lines(path):
        batch.append(row)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


_POOL_LOCK = threading.Lock()
_POOL_USERS: list[Any] = []  # the pool to restore, held while any part is being written


@contextmanager
def _system_arrow_pool() -> Iterator[None]:
    """Use Arrow's system allocator while a part is written, then restore the previous default.

    The default (mimalloc) keeps freed buffers, which measured about 35 MB more per part on Linux and
    broke the 1M-records/200 MB budget (NFR2). Reference-counted, as parts may finish in parallel threads.
    """
    import pyarrow as pa

    with _POOL_LOCK:
        if not _POOL_USERS:
            previous = pa.default_memory_pool()
            pa.set_memory_pool(pa.system_memory_pool())
        else:
            previous = _POOL_USERS[0]
        _POOL_USERS.append(previous)
    try:
        yield
    finally:
        with _POOL_LOCK:
            _POOL_USERS.pop()
            if not _POOL_USERS:
                pa.set_memory_pool(previous)
                pa.system_memory_pool().release_unused()


def _to_parquet(
    buffer: Path,
    target: Path,
    dest: m.Destination,
    group_bytes: int | None = None,
    batch_rows: int | None = None,
) -> list[str]:
    with _system_arrow_pool():
        return _write_parquet(buffer, target, dest, group_bytes, batch_rows)


def _write_parquet(
    buffer: Path, target: Path, dest: m.Destination, group_bytes: int | None, batch_rows: int | None = None
) -> list[str]:
    """Stream the buffered NDJSON into Parquet in bounded batches (NFR2), in three passes:
    field kinds (which columns conflict), the unified Arrow schema, then the write itself."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    kinds = _field_kinds(_lines(buffer))
    conflicts = {k for k, ks in kinds.items() if not _compatible(ks)}
    arrow_errors = (pa.ArrowInvalid, pa.ArrowTypeError, pa.ArrowNotImplementedError)

    def schema_of(stringified: set[str]) -> Any:
        schemas = [
            pa.Table.from_pylist(_stringify(b, stringified)).schema for b in _batches(buffer, batch_rows)
        ]
        return pa.unify_schemas(schemas, promote_options="permissive") if schemas else pa.schema([])

    try:
        schema = schema_of(conflicts)
    except arrow_errors:
        # conflicts deep inside nested values: keep those nested fields as JSON text
        conflicts |= {k for k, ks in kinds.items() if ks & {"object", "array"}}
        schema = schema_of(conflicts)
    codec = {"none": "NONE", "gzip": "GZIP", "zstd": "ZSTD", "snappy": "SNAPPY"}[dest.compression]
    if group_bytes is None:
        group_bytes = _reference("row_group_bytes")
    with pq.ParquetWriter(target, schema, compression=codec) as out:
        pending: list[Any] = []  # Arrow batches (compact, columnar) waiting to fill a row group
        held_bytes = 0

        def flush() -> None:
            table = pa.Table.from_batches(pending, schema)
            out.write_table(table, row_group_size=table.num_rows)  # exactly one row group
            pending.clear()

        for batch in _batches(buffer, batch_rows):
            arrow = pa.RecordBatch.from_pylist(_stringify(batch, conflicts), schema=schema)
            pending.append(arrow)
            held_bytes += arrow.nbytes
            if held_bytes >= group_bytes:
                flush()
                held_bytes = 0
        if pending:
            flush()
    return [f"{c}: mixed types written as string (parquet)" for c in sorted(conflicts)]


_AVRO_TYPES = {"bool": "boolean", "int": "long", "float": "double", "string": "string"}


def _avro_name(name: str) -> str:
    """Avro field names must match [A-Za-z_][A-Za-z0-9_]*."""
    clean = "".join(c if c.isalnum() or c == "_" else "_" for c in name)
    return clean if clean and (clean[0].isalpha() or clean[0] == "_") else f"_{clean}"


def _to_avro(buffer: Path, target: Path, dest: m.Destination) -> list[str]:
    import fastavro

    plan: dict[str, tuple[str, str]] = {}  # field -> (avro name, avro type)
    coerced: list[str] = []
    for name, ks in _field_kinds(_lines(buffer)).items():  # pass 1 (streamed): the schema
        real = ks - {"null"}
        if real == {"int", "float"}:
            avro_type = "double"
        elif len(real) == 1 and next(iter(real)) in _AVRO_TYPES:
            avro_type = _AVRO_TYPES[next(iter(real))]
        else:
            avro_type = "string"
            if real:
                coerced.append(name)
        plan[name] = (_avro_name(name), avro_type)
    schema = fastavro.parse_schema(
        {
            "type": "record",
            "name": "Record",
            "fields": [{"name": n, "type": ["null", t], "default": None} for n, t in plan.values()],
        }
    )

    def convert(value: Any, avro_type: str) -> Any:
        if value is None:
            return None
        if avro_type == "string" and not isinstance(value, str):
            return _cell(value)
        if avro_type == "double":
            return float(value)
        return value

    def records() -> Iterator[dict[str, Any]]:
        for row in _lines(buffer):  # pass 2 (streamed): the records
            yield {plan[k][0]: convert(v, plan[k][1]) for k, v in row.items()}

    codec = {"none": "null", "gzip": "deflate", "zstd": "zstandard", "snappy": "snappy"}[dest.compression]
    with target.open("wb") as out:
        fastavro.writer(out, schema, records(), codec=codec)
    return [f"{c}: written as string (avro)" for c in sorted(coerced)]
