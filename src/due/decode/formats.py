"""Per-format decoding. Each returns a selection (list/iterator of items) for `normalize`."""

from __future__ import annotations

import csv
import io
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from due.decode import xmlsel
from due.decode.select import select_json
from due.errors import DecodeError, MissingExtra
from due.resources import check_parse
from due.spec import models as m
from due.spec.loader import builtin_defaults

Body = bytes | Path


def _bytes(body: Body) -> bytes:
    return body.read_bytes() if isinstance(body, Path) else body


def _text_lines(body: Body, encoding: str) -> Iterator[str]:
    if isinstance(body, Path):
        with body.open("r", encoding=encoding, newline="") as fh:
            yield from fh
    else:
        yield from io.StringIO(body.decode(encoding), newline="")


def decode(fmt: str, body: Body, spec: m.Decode, records: str | None) -> Any:
    if fmt == "json":
        raw = _bytes(body)
        check_parse(len(raw))  # refuse a body that would not fit the memory budget (ADR-012 §2)
        return select_json(json.loads(raw), records)
    if fmt == "ndjson":
        return _ndjson(body, spec, records)
    if fmt in ("csv", "tsv"):
        return _csv(body, spec, tab=fmt == "tsv")
    if fmt == "xml":
        return xmlsel.records(_bytes(body), records, spec)
    if fmt == "text":
        return _text(body, spec)
    if fmt == "excel":
        return _excel(body, spec)
    if fmt == "parquet":
        return _parquet(body)
    if fmt == "avro":
        return _avro(body)
    if fmt == "hook":  # handled by the source (needs the project root); never reaches here
        raise DecodeError("decode format 'hook' must be handled by the source")
    raise DecodeError(f"unsupported format {fmt!r}")


def _encoding(spec: m.Decode) -> str:
    return spec.encoding or str(builtin_defaults()["internal"]["extract"]["csv_encoding"])


def _ndjson(body: Body, spec: m.Decode, records: str | None) -> Iterator[Any]:
    for number, line in enumerate(_text_lines(body, _encoding(spec)), start=1):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError as exc:
            raise DecodeError(f"invalid JSON on line {number}: {exc.msg}") from exc
        selected = select_json(item, records) if records else item
        if isinstance(selected, list):
            yield from selected
        else:
            yield selected


def _csv(body: Body, spec: m.Decode, *, tab: bool) -> Iterator[dict[str, Any]]:
    delimiter = spec.delimiter or ("\t" if tab else ",")
    quotechar = spec.quotechar or '"'
    lines = _text_lines(body, _encoding(spec))
    if spec.header is False:
        for row in csv.reader(lines, delimiter=delimiter, quotechar=quotechar):
            yield {f"col_{i}": v for i, v in enumerate(row, start=1)}
        return
    for named in csv.DictReader(lines, delimiter=delimiter, quotechar=quotechar):
        record: dict[Any, Any] = dict(named)
        extra = record.pop(None, None)  # values beyond the header columns
        if extra:
            record["_extra"] = extra
        yield record


def _text(body: Body, spec: m.Decode) -> Iterator[Any]:
    pattern = re.compile(spec.line_regex) if spec.line_regex else None
    for line in _text_lines(body, _encoding(spec)):
        line = line.rstrip("\r\n")
        if not line:
            continue
        if pattern is None:
            yield line
            continue
        match = pattern.search(line)
        if match:
            yield match.groupdict() or {"match": match.group(0)}


def _excel(body: Body, spec: m.Decode) -> Iterator[dict[str, Any]]:
    try:
        import openpyxl
    except ImportError as exc:
        raise MissingExtra("excel", "Excel decoding") from exc
    source = body if isinstance(body, Path) else io.BytesIO(body)
    book = openpyxl.load_workbook(source, read_only=True, data_only=True)
    try:
        sheet = book.worksheets[spec.sheet] if isinstance(spec.sheet, int) else (
            book[spec.sheet] if spec.sheet else book.worksheets[0])  # fmt: skip
        header_row = spec.header_row or 1
        rows = sheet.iter_rows(values_only=True)
        header: list[str] = []
        for number, row in enumerate(rows, start=1):
            if number < header_row:
                continue
            if number == header_row:
                header = [str(c) if c is not None else f"col_{i}" for i, c in enumerate(row, start=1)]
                continue
            if all(c is None for c in row):
                continue
            yield dict(zip(header, row, strict=False))
    finally:
        book.close()


def _avro(body: Body) -> Iterator[dict[str, Any]]:
    try:
        import fastavro
    except ImportError as exc:
        raise MissingExtra("avro", "Avro decoding") from exc
    source = body if isinstance(body, Path) else io.BytesIO(body)
    handle = source.open("rb") if isinstance(source, Path) else source
    try:
        for record in fastavro.reader(handle):
            yield dict(record)  # type: ignore[arg-type]
    finally:
        handle.close()


def _parquet(body: Body) -> Iterator[dict[str, Any]]:
    try:
        import pyarrow.parquet as pq
    except ImportError as exc:
        raise MissingExtra("parquet", "Parquet decoding") from exc
    source = body if isinstance(body, Path) else io.BytesIO(body)
    for batch in pq.ParquetFile(source).iter_batches():
        yield from batch.to_pylist()
