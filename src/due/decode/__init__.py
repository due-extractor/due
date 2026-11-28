"""Decoders (SPEC §3.3–3.4): response bytes or a downloaded file → records, exactly as returned.

Formats: json, ndjson, xml (incl. SOAP), csv, tsv, excel (extra), parquet (extra), text, plus zip/gzip
archives. `auto` decides from magic bytes, Content-Type and the URL's file extension.
"""

from __future__ import annotations

import fnmatch
import gzip
import io
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from due.decode import formats
from due.decode.select import normalize
from due.errors import DecodeError, DueError, MissingExtra
from due.spec import models as m
from due.spec.loader import builtin_defaults

Body = bytes | Path

_GZIP_MAGIC = b"\x1f\x8b"
_ZIP_MAGIC = b"PK\x03\x04"
_PARQUET_MAGIC = b"PAR1"
_AVRO_MAGIC = bytes.fromhex("4f626a01")  # "Obj" + version 1
_ZSTD_MAGIC = bytes.fromhex("28b52ffd")
_BY_CONTENT_TYPE = (
    ("ndjson", "ndjson"), ("jsonl", "ndjson"), ("json", "json"), ("xml", "xml"),
    ("csv", "csv"), ("tab-separated", "tsv"), ("parquet", "parquet"),
    ("spreadsheetml", "excel"), ("ms-excel", "excel"), ("text/plain", "text"),
)  # fmt: skip
_BY_EXTENSION = {
    ".json": "json", ".ndjson": "ndjson", ".jsonl": "ndjson", ".xml": "xml", ".csv": "csv",
    ".tsv": "tsv", ".txt": "text", ".log": "text", ".parquet": "parquet", ".xlsx": "excel", ".avro": "avro",
}  # fmt: skip


@dataclass(frozen=True)
class DecodeInput:
    body: Body
    content_type: str | None = None
    url: str = ""


def _extract_setting(name: str) -> int:
    return int(builtin_defaults()["internal"]["extract"][name])


def _head(body: Body, size: int = len(_ZIP_MAGIC)) -> bytes:
    if isinstance(body, Path):
        with body.open("rb") as fh:
            return fh.read(size)
    return body[:size]


def _extension(name: str) -> str:
    name = name.split("?", 1)[0].lower()
    for ext in sorted(_BY_EXTENSION, key=len, reverse=True):
        if name.endswith((ext, ext + ".gz", ext + ".zst")):
            return _BY_EXTENSION[ext]
    return ""


def sniff(inp: DecodeInput) -> str:
    """Pick a format for `auto` (archives are unwrapped before this is called)."""
    head = _head(inp.body)
    if head.startswith(_PARQUET_MAGIC):
        return "parquet"
    if head.startswith(_AVRO_MAGIC):
        return "avro"
    if head.startswith(_ZIP_MAGIC) and _extension(inp.url) == "excel":
        return "excel"
    ctype = (inp.content_type or "").lower()
    for needle, fmt in _BY_CONTENT_TYPE:
        if needle in ctype:
            return fmt
    by_ext = _extension(inp.url)
    if by_ext:
        return by_ext
    first = _head(inp.body, _extract_setting("sniff_bytes")).lstrip()[:1]
    if first in (b"{", b"["):
        return "json"
    if first == b"<":
        return "xml"
    return "text"


def _gunzip(body: Body) -> Body:
    if isinstance(body, Path):
        out = body.with_suffix(body.suffix + ".unz")
        with gzip.open(body, "rb") as src, out.open("wb") as dst:
            while chunk := src.read(1 << 20):  # due: allow-literal — 1 MiB copy buffer
                dst.write(chunk)
        return out
    return gzip.decompress(body)


def _unzstd(body: Body) -> bytes:
    try:
        import zstandard
    except ImportError as exc:
        raise MissingExtra("zstd", "zstd-compressed payloads") from exc
    raw = body.read_bytes() if isinstance(body, Path) else body
    return zstandard.ZstdDecompressor().stream_reader(io.BytesIO(raw)).read()


def decode_records(
    inp: DecodeInput, spec: m.Decode, records: str | None, scalar_field: str
) -> Iterator[dict[str, Any]]:
    """Yield records from a body. Raises DecodeError with a helpful message on failure."""
    body = inp.body
    archive = spec.archive
    head = _head(body)
    unpacked: Path | None = None
    if archive is None and head.startswith(_ZSTD_MAGIC):
        body = _unzstd(body)
        head = _head(body)
    if archive == "gzip" or (archive is None and head.startswith(_GZIP_MAGIC)):
        body = _gunzip(body)
        unpacked = body if isinstance(body, Path) else None
        head = _head(body)
    try:
        yield from _decode_unwrapped(body, head, inp, spec, records, scalar_field)
    finally:
        if unpacked is not None:  # temp file created by _gunzip for downloaded files
            unpacked.unlink(missing_ok=True)


def _decode_unwrapped(
    body: Body, head: bytes, inp: DecodeInput, spec: m.Decode, records: str | None, scalar_field: str
) -> Iterator[dict[str, Any]]:
    archive = spec.archive
    is_zip = archive == "zip" or (archive is None and head.startswith(_ZIP_MAGIC) and spec.format != "excel"
                                  and _extension(inp.url) != "excel")  # fmt: skip
    if is_zip:
        yield from _zip_members(body, inp, spec, records, scalar_field)
        return
    fmt = spec.format if spec.format != "auto" else sniff(DecodeInput(body, inp.content_type, inp.url))
    try:
        raw = formats.decode(fmt, body, spec, records)
        yield from normalize(raw, scalar_field)
    except DueError:  # DecodeError, MissingExtra, …: already precise
        raise
    except Exception as exc:  # malformed payloads of any kind
        raise DecodeError(f"could not decode {fmt} response from {inp.url or 'body'}: {exc}") from exc


def _zip_members(
    body: Body, inp: DecodeInput, spec: m.Decode, records: str | None, scalar_field: str
) -> Iterator[dict[str, Any]]:
    source = body if isinstance(body, Path) else io.BytesIO(body)
    try:
        archive = zipfile.ZipFile(source)
    except zipfile.BadZipFile as exc:
        raise DecodeError(f"not a valid zip archive: {inp.url}") from exc
    with archive:
        names = [n for n in archive.namelist() if not n.endswith("/")]
        chosen = [n for n in names if fnmatch.fnmatch(n, spec.member)] if spec.member else names
        if not chosen:
            shown = names[: _extract_setting("error_list_items")]
            raise DecodeError(f"no zip member matches {spec.member!r} (members: {shown})")
        member_spec = spec.model_copy(update={"archive": None})
        for name in chosen:
            data = archive.read(name)
            yield from decode_records(DecodeInput(data, None, name), member_spec, records, scalar_field)
