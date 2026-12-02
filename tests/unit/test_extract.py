"""M3 extraction: decoders, paginators, sources, windows, preview (offline, mock transport)."""

from __future__ import annotations

import asyncio
import gzip
import io
import json
import zipfile
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from due.decode import DecodeInput, decode_records, sniff
from due.decode.select import auto_detect, normalize, select_json
from due.decode.xmlsel import element_to_record
from due.errors import DecodeError, MissingExtra, PaginationLoop, SourceError
from due.http import FakeClock, HttpClient
from due.paginate import LoopGuard, NoPagination, PageInfo
from due.preview import preview
from due.secrets import SecretResolver
from due.sources import StreamExtractor, dumps_record
from due.sources.window import (
    Window,
    format_cursor,
    incremental_params,
    initial_window,
    partition_slug,
    partitions,
    slices,
)
from due.spec import models as m
from due.spec.loader import load_project
from due.spec.templating import TemplateEngine
from tests.unit.test_http import make_source

Handler = Callable[[httpx.Request], httpx.Response]
D = m.Decode(format="auto")

# ---------------------------------------------------------------- decoders


def rec(
    body: bytes, ctype: str | None = None, url: str = "u", spec: m.Decode = D, records: str | None = None
) -> list[Any]:
    return list(decode_records(DecodeInput(body, ctype, url), spec, records, "value"))


def test_json_selectors_and_scalars() -> None:
    assert rec(b'{"data": {"items": [{"a": 1}]}}') == [{"a": 1}]
    assert rec(b"[1, 2]") == [{"value": 1}, {"value": 2}]
    assert rec(b'{"x": 1}', records="$") == [{"x": 1}]
    assert rec(b'{"r": {"s": [{"b": 2}]}}', records="r.s") == [{"b": 2}]
    assert rec(b'{"single": true}') == [{"single": True}]
    assert rec(b'{"r": null}', records="r") == []
    with pytest.raises(DecodeError, match="invalid records selector"):
        rec(b"{}", records="[[")
    with pytest.raises(DecodeError, match="could not decode json"):
        rec(b"{not json", ctype="application/json")


def test_ndjson_csv_tsv_text() -> None:
    assert rec(b'{"a":1}\n\n{"a":2}\n', ctype="application/x-ndjson") == [{"a": 1}, {"a": 2}]
    with pytest.raises(DecodeError, match="line 2"):
        rec(b'{"a":1}\n{bad\n', spec=m.Decode(format="ndjson"))
    assert rec(b'{"w":[{"a":1},{"a":2}]}\n', spec=m.Decode(format="ndjson"), records="w") == [
        {"a": 1},
        {"a": 2},
    ]
    assert rec("﻿a,b\n1,2\n".encode(), ctype="text/csv") == [{"a": "1", "b": "2"}]  # BOM stripped
    assert rec(b"a\tb\n1\t2\n", url="x.tsv") == [{"a": "1", "b": "2"}]
    assert rec(b"1;2\n", spec=m.Decode(format="csv", delimiter=";", header=False)) == [
        {"col_1": "1", "col_2": "2"}
    ]
    assert rec(b"a,b\n1,2,3\n", spec=m.Decode(format="csv")) == [{"a": "1", "b": "2", "_extra": ["3"]}]
    assert rec(b"one\n\ntwo\n", spec=m.Decode(format="text")) == [{"value": "one"}, {"value": "two"}]
    regex = m.Decode(format="text", line_regex=r"(?P<level>\w+): (?P<msg>.+)")
    assert rec(b"INFO: up\nnoise\n", spec=regex) == [{"level": "INFO", "msg": "up"}]


ECB = b"""<?xml version="1.0"?><gesmes:Envelope xmlns:gesmes="http://www.gesmes.org/xml/2002-08-01"
 xmlns="http://www.ecb.int/vocabulary/2002-08-01/eurofxref"><Cube><Cube time="2026-11-27">
 <Cube currency="USD" rate="1.09"/><Cube currency="JPY" rate="174.8"/></Cube></Cube></gesmes:Envelope>"""
NS = {"e": "http://www.ecb.int/vocabulary/2002-08-01/eurofxref"}


def test_xml_xpath_inherit_and_shapes() -> None:
    spec = m.Decode(format="xml", namespaces=NS, xml=m.XmlOptions(inherit_attributes=["time"]))
    assert rec(ECB, spec=spec, records="//e:Cube[@currency]") == [
        {"time": "2026-11-27", "currency": "USD", "rate": "1.09"},
        {"time": "2026-11-27", "currency": "JPY", "rate": "174.8"},
    ]
    assert rec(b"<a><b>1</b><b>2</b><c x='1'>t</c></a>", url="x.xml") == [
        {"b": ["1", "2"], "c": {"x": "1", "value": "t"}}
    ]
    assert rec(b"<r><i>1</i></r>", spec=m.Decode(format="xml"), records="/r/i") == [{"value": "1"}]
    with pytest.raises(DecodeError, match="invalid XML"):
        rec(b"<a>", spec=m.Decode(format="xml"))


def test_xml_bomb_is_rejected() -> None:
    bomb = b'<?xml version="1.0"?><!DOCTYPE l [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;">]><l>&b;</l>'
    with pytest.raises(DecodeError):
        rec(bomb, spec=m.Decode(format="xml"))


def test_archives_and_files(tmp_path: Path) -> None:
    assert rec(gzip.compress(b'[{"a": 1}]')) == [{"a": 1}]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("data/one.csv", "a\n1\n")
        zf.writestr("data/two.csv", "a\n2\n")
        zf.writestr("readme.txt", "ignore me")
    assert rec(buf.getvalue(), spec=m.Decode(format="auto", member="data/*.csv")) == [{"a": "1"}, {"a": "2"}]
    with pytest.raises(DecodeError, match="no zip member"):
        rec(buf.getvalue(), spec=m.Decode(format="auto", member="*.json"))
    with pytest.raises(DecodeError, match="not a valid zip"):
        rec(b"PK\x03\x04garbage", spec=m.Decode(format="auto", archive="zip"))
    f = tmp_path / "big.ndjson.gz"
    f.write_bytes(gzip.compress(b'{"a":1}\n{"a":2}\n'))
    assert list(decode_records(DecodeInput(f, None, "big.ndjson.gz"), D, None, "v")) == [{"a": 1}, {"a": 2}]


def test_sniffing() -> None:
    assert sniff(DecodeInput(b"PAR1....", None, "")) == "parquet"
    assert sniff(DecodeInput(b"PK\x03\x04", None, "book.xlsx")) == "excel"
    assert sniff(DecodeInput(b"x", "application/geo+json", "")) == "json"
    assert sniff(DecodeInput(b"x", None, "f.jsonl")) == "ndjson"
    assert sniff(DecodeInput(b"  <x/>", None, "")) == "xml"
    assert sniff(DecodeInput(b"hello", None, "")) == "text"


def test_missing_extras(monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins

    real = builtins.__import__

    def blocked(name: str, *a: Any, **k: Any) -> Any:
        if name.startswith(("openpyxl", "pyarrow")):
            raise ImportError(name)
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", blocked)
    with pytest.raises(MissingExtra, match="excel"):
        rec(b"x", spec=m.Decode(format="excel"))
    with pytest.raises(MissingExtra, match="parquet"):
        rec(b"x", spec=m.Decode(format="parquet"))


def test_select_helpers() -> None:
    assert auto_detect({"results": [1]}) == [1]
    assert auto_detect({"data": {"list": [2]}}) == [2]
    assert auto_detect({"meta": 1}) == {"meta": 1}
    assert select_json([1], None) == [1]
    assert list(normalize(iter([{"a": 1}, None, 3]), "v")) == [{"a": 1}, {"v": 3}]
    assert dumps_record({"d": date(2026, 1, 2)}) == '{"d":"2026-01-02"}'


def test_element_to_record_ignores_comments() -> None:
    from defusedxml import ElementTree as ET

    el = ET.fromstring("<a><!-- c --><b>1</b></a>")
    assert element_to_record(el) == {"b": "1"}


# ---------------------------------------------------------------- windows & partitions


def test_windows_slices_and_formats() -> None:
    start, end = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 3, 12, tzinfo=UTC)
    w = Window(start, end)
    assert w.id == "20260101T000000Z_20260103T120000Z"
    assert [s.id for s in slices(w, timedelta(days=1))] == [
        "20260101T000000Z_20260102T000000Z", "20260102T000000Z_20260103T000000Z", "20260103T000000Z_20260103T120000Z",
    ]  # fmt: skip
    assert slices(Window(5, None), timedelta(days=1)) == [Window(5, None)]
    assert format_cursor(start, "iso") == "2026-01-01T00:00:00Z"
    assert format_cursor(start, "epoch") == 1767225600
    assert format_cursor(start, "epoch_ms") == 1767225600000
    assert format_cursor(start, "date('%Y-%m-%d')") == "2026-01-01"
    assert format_cursor(42, "iso") == 42 and format_cursor(None, "iso") is None
    assert Window(None, 7).id == "open_7"


def test_initial_window_and_params(tmp_path: Path) -> None:
    _, stream = make_source(
        tmp_path, stream_block="request: { path: /x }\nincremental:\n  cursor_field: t\n  param: since\n"
        "  end_param: until\n  param_format: \"date('%Y-%m-%d')\"\n  start: \"{{ today() - days(2) }}\"\n",
    )  # fmt: skip
    now = datetime(2026, 11, 28, 12, tzinfo=UTC)
    win = initial_window(stream, TemplateEngine(clock=lambda: now), now)
    assert win is not None and win.end == now - timedelta(minutes=1)
    assert incremental_params(stream, win) == {
        "since": format_cursor(win.start, "date('%Y-%m-%d')"),
        "until": "2026-11-28",
    }
    assert incremental_params(stream, None) == {}
    _, ints = make_source(
        tmp_path,
        stream_block="request: { path: /x }\nincremental: { cursor_field: id, cursor_type: int, start: '10' }",
    )
    w2 = initial_window(ints, TemplateEngine(), now)
    assert w2 is not None and (w2.start, w2.end) == (10, None)
    _, epochs = make_source(
        tmp_path,
        stream_block="request: { path: /x }\nincremental: { cursor_field: t, cursor_type: epoch_ms, start: 1767225600000 }",
    )
    w3 = initial_window(epochs, TemplateEngine(), now)
    assert w3 is not None and w3.start == datetime(2026, 1, 1, tzinfo=UTC)
    _, full = make_source(tmp_path)
    assert initial_window(full, TemplateEngine(), now) is None


def test_partitions_and_slugs(tmp_path: Path) -> None:
    _, stream = make_source(
        tmp_path, stream_block="request: { path: /x }\nmatrix: { repo: [a/B, c], region: [eu] }"
    )
    assert partitions(stream) == [{"repo": "a/B", "region": "eu"}, {"repo": "c", "region": "eu"}]
    assert partition_slug({"repo": "python/cpython"}) == "repo=python__cpython"
    assert partition_slug({"q": "a b!", "n": 1}) == "q=a_b,n=1"
    assert partition_slug({}) is None
    _, plain = make_source(tmp_path)
    assert partitions(plain) == [{}]


# ---------------------------------------------------------------- paginators through the extractor


def extract(
    tmp_path: Path, stream_block: str, handler: Handler, source_block: str = "", **kwargs: Any
) -> tuple[list[Any], list[httpx.Request]]:
    source, stream = make_source(tmp_path, source_block, stream_block)
    seen: list[httpx.Request] = []

    def wrapped(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        return handler(r)

    async def go() -> list[Any]:
        c = HttpClient(source, resolver=SecretResolver(env={}), transport=httpx.MockTransport(wrapped),
                       clock=FakeClock(), project_root=tmp_path)  # fmt: skip
        async with c:
            ex = StreamExtractor("items", stream, c, root=tmp_path, workdir=tmp_path)
            if kwargs.pop("parents", None) is not None:
                return [p async for p in ex.pages_for_parents(kwargs.pop("parent_records"), **kwargs)]
            return [p async for p in ex.pages(**kwargs)]

    return asyncio.run(go()), seen


def test_page_number_with_total_pages(tmp_path: Path) -> None:
    def h(r: httpx.Request) -> httpx.Response:
        page = int(r.url.params["page"])
        return httpx.Response(200, json={"info": {"pages": 3}, "results": [{"p": page}] * 2})

    pages, seen = extract(
        tmp_path,
        "request: { path: /x }\nrecords: results\npaginate: { type: page_number, total_pages_path: info.pages }",
        h,
    )
    assert [p.records[0]["p"] for p in pages] == [1, 2, 3] and len(seen) == 3


def test_page_number_stops_on_short_page(tmp_path: Path) -> None:
    def h(r: httpx.Request) -> httpx.Response:
        n = 2 if r.url.params["page"] == "1" else 1
        return httpx.Response(200, json=[{"i": i} for i in range(n)])

    pages, seen = extract(
        tmp_path, "request: { path: /x }\npaginate: { type: page_number, size_param: per, size: 2 }", h
    )
    assert len(pages) == 2 and seen[0].url.params["per"] == "2"


def test_offset_limit_with_total(tmp_path: Path) -> None:
    def h(r: httpx.Request) -> httpx.Response:
        skip = int(r.url.params["skip"])
        return httpx.Response(
            200, json={"total": 5, "products": [{"i": i} for i in range(skip, min(skip + 2, 5))]}
        )

    pages, _ = extract(
        tmp_path,
        "request: { path: /x }\nrecords: products\npaginate: { type: offset_limit, offset_param: skip, limit: 2, total_path: total }",
        h,
    )
    assert sum(len(p.records) for p in pages) == 5


def test_cursor_query_body_and_graphql_variables(tmp_path: Path) -> None:
    def h(r: httpx.Request) -> httpx.Response:
        cur = r.url.params.get("c")
        return httpx.Response(
            200, json={"items": [{"c": cur}], "next": {"None": "A", "A": "B", "B": None}[str(cur)]}
        )

    pages, _ = extract(
        tmp_path,
        "request: { path: /x }\nrecords: items\npaginate: { type: cursor, cursor_path: next, param: c }",
        h,
    )
    assert [p.records[0]["c"] for p in pages] == [None, "A", "B"]

    def gql(r: httpx.Request) -> httpx.Response:
        after = json.loads(r.content)["variables"].get("after")
        nxt = None if after else "cur1"
        return httpx.Response(
            200,
            json={"data": {"x": {"nodes": [{"after": after}], "pageInfo": {"end": nxt, "more": bool(nxt)}}}},
        )

    block = (
        "type: graphql\ngraphql: { endpoint: /graphql, query: 'q', variables: { first: 2 } }\nrecords: data.x.nodes\n"
        "paginate: { type: cursor, cursor_path: data.x.pageInfo.end, has_more_path: data.x.pageInfo.more, param: after, in: variables }"
    )
    pages, seen = extract(tmp_path, block, gql)
    assert [p.records[0]["after"] for p in pages] == [None, "cur1"]
    assert json.loads(seen[0].content)["variables"] == {"first": 2}

    def body_cursor(r: httpx.Request) -> httpx.Response:
        tok = (json.loads(r.content) if r.content else {}).get("token")
        return httpx.Response(200, json={"rows": [{"t": tok}], "next": None if tok else "T"})

    pages, _ = extract(
        tmp_path,
        "request: { method: POST, path: /x, json: { q: 1 } }\nrecords: rows\npaginate: { type: cursor, cursor_path: next, param: token, in: body }",
        body_cursor,
    )
    assert [p.records[0]["t"] for p in pages] == [None, "T"]


def test_next_url_and_link_header(tmp_path: Path) -> None:
    def h(r: httpx.Request) -> httpx.Response:
        nxt = "https://api.test/items?offset=2" if "offset" not in r.url.params else None
        return httpx.Response(200, json={"results": [{"u": str(r.url)}], "next": nxt})

    pages, seen = extract(
        tmp_path,
        "request: { path: /items, params: { limit: 2 } }\nrecords: results\npaginate: { type: next_url, next_path: next }",
        h,
    )
    assert len(pages) == 2 and seen[1].url.params.get("limit") is None  # next URL carries its own query

    def link(r: httpx.Request) -> httpx.Response:
        headers = (
            {"Link": '<https://api.test/items?page=2>; rel="next"'} if "page" not in r.url.params else {}
        )
        return httpx.Response(200, json=[{"a": 1}], headers=headers)

    pages, _ = extract(tmp_path, "request: { path: /items }\npaginate: { type: link_header }", link)
    assert len(pages) == 2


def test_loop_guard_stops_repeating_api(tmp_path: Path) -> None:
    always_same = lambda r: httpx.Response(200, json={"items": [{"a": 1}], "next": "SAME"})  # noqa: E731
    with pytest.raises(PaginationLoop, match="already requested"):
        extract(
            tmp_path,
            "request: { path: /x }\nrecords: items\npaginate: { type: cursor, cursor_path: next, param: c }",
            always_same,
        )
    guard = LoopGuard(NoPagination())
    parts = guard.first(make_parts())
    assert guard.next(parts, PageInfo(httpx.Response(200), None, 0, 1)) is None


def make_parts() -> Any:
    from due.http.request import RequestParts

    return RequestParts("GET", "/x", {}, {}, None)


def test_time_window_slices_drive_params(tmp_path: Path) -> None:
    def h(r: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[{"from": r.url.params["from"], "to": r.url.params["to"]}])

    block = (
        "request: { path: /x }\nincremental: { cursor_field: t, param: from, end_param: to, param_format: \"date('%Y-%m-%d')\" }\n"
        "paginate: { type: time_window, window_size: 1d }"
    )
    win = Window(datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 3, tzinfo=UTC))
    pages, _ = extract(tmp_path, block, h, window=win)
    assert [p.records[0] for p in pages] == [
        {"from": "2026-01-01", "to": "2026-01-02"},
        {"from": "2026-01-02", "to": "2026-01-03"},
    ]


def test_hook_paginator_and_hook_decoder(tmp_path: Path) -> None:
    (tmp_path / "hooks").mkdir()
    (tmp_path / "hooks" / "h.py").write_text(
        "def nxt(parts, page, ctx):\n    return {'params': {'p': 2}} if page.number == 1 else None\n"
        "def parse(body, ctx):\n    return [{'line': x} for x in body.decode().split('|')]\n",
        encoding="utf-8",
    )
    pages, seen = extract(tmp_path, "request: { path: /x }\ndecode: { format: hook, hook: 'hooks.h:parse' }\npaginate: { type: hook, hook: 'hooks.h:nxt' }",
                          lambda r: httpx.Response(200, text="a|b"))  # fmt: skip
    assert [r["line"] for p in pages for r in p.records] == ["a", "b", "a", "b"] and seen[1].url.params[
        "p"
    ] == "2"


# ---------------------------------------------------------------- source types


def test_graphql_errors_raise(tmp_path: Path) -> None:
    block = "type: graphql\ngraphql: { endpoint: /graphql, query: '{ x }' }\nrecords: data.x"
    with pytest.raises(SourceError, match="GraphQL errors: boom"):
        extract(
            tmp_path,
            block,
            lambda r: httpx.Response(200, json={"errors": [{"message": "boom"}], "data": None}),
        )
    pages, _ = extract(
        tmp_path,
        block,
        lambda r: httpx.Response(200, json={"errors": [{"message": "partial"}], "data": {"x": [{"a": 1}]}}),
    )
    assert pages[0].records == [{"a": 1}]


def test_soap_envelope_and_headers(tmp_path: Path) -> None:
    block = (
        "type: soap\nsoap: { endpoint: /calc.asmx, action: 'http://t/Add', envelope: '<Add><a>{{ partition.a }}</a></Add>' }\n"
        "decode: { format: xml, namespaces: { t: 'http://t/' } }\nrecords: '//t:AddResult'"
    )
    body = b'<s:Envelope xmlns:s="x"><s:Body><AddResponse xmlns="http://t/"><AddResult>42</AddResult></AddResponse></s:Body></s:Envelope>'
    pages, seen = extract(
        tmp_path,
        block,
        lambda r: httpx.Response(200, content=body, headers={"content-type": "text/xml"}),
        partition={"a": 40},
    )
    assert pages[0].records == [{"value": "42"}]
    assert seen[0].headers["SOAPAction"] == "http://t/Add" and seen[0].content == b"<Add><a>40</a></Add>"
    _, seen12 = extract(tmp_path, block.replace("action: 'http://t/Add'", "action: 'http://t/Add', version: '1.2'"),
                              lambda r: httpx.Response(200, content=body), partition={"a": 1})  # fmt: skip
    assert "application/soap+xml" in seen12[0].headers["content-type"]


def test_file_stream_download_is_decoded_and_cleaned(tmp_path: Path) -> None:
    csv_gz = gzip.compress(b"a,b\n1,2\n3,4\n")
    pages, _ = extract(tmp_path, "type: file\nrequest: { path: /export.csv.gz }",
                       lambda r: httpx.Response(200, content=csv_gz))  # fmt: skip
    assert pages[0].records == [{"a": "1", "b": "2"}, {"a": "3", "b": "4"}]
    assert not list(tmp_path.glob("due-*.download*"))  # temp files removed


def test_report_create_poll_download(tmp_path: Path) -> None:
    state = {"polls": 0}

    def h(r: httpx.Request) -> httpx.Response:
        if r.method == "POST":
            return httpx.Response(200, json={"report": {"id": 7}})
        if r.url.path == "/reports/7":
            state["polls"] += 1
            done = state["polls"] >= 3
            return httpx.Response(
                200, json={"status": "DONE" if done else "RUNNING", "file": "https://files.test/7.csv"}
            )
        if r.url.host == "files.test":
            return httpx.Response(200, content=b"k\n1\n2\n", headers={"content-type": "text/csv"})
        return httpx.Response(404)

    block = """\
type: report
steps:
  create: { request: { method: POST, path: /reports }, extract: { id: report.id } }
  poll: { request: { path: "/reports/{{ steps.create.id }}" }, until: "status == 'DONE'", interval: 5s, timeout: 1m }
  download: { request: { url: "{{ steps.poll.file }}" } }
"""
    pages, _ = extract(tmp_path, block, h)
    assert pages[0].records == [{"k": "1"}, {"k": "2"}] and state["polls"] == 3


def test_report_failure_timeout_and_inline_records(tmp_path: Path) -> None:
    base = "type: report\nsteps:\n  create: { request: { method: POST, path: /r } }\n"
    failing = (
        base
        + "  poll: { request: { path: /r/1 }, until: \"status == 'DONE'\", fail_if: \"status == 'FAILED'\" }\n"
    )
    with pytest.raises(SourceError, match="report failed"):
        extract(tmp_path, failing, lambda r: httpx.Response(200, json={"status": "FAILED"}))
    slow = (
        base
        + "  poll: { request: { path: /r/1 }, until: \"status == 'DONE'\", interval: 10s, timeout: 30s }\n"
    )
    with pytest.raises(SourceError, match="not ready"):
        extract(tmp_path, slow, lambda r: httpx.Response(200, json={"status": "RUNNING"}))
    inline = base + "  poll: { request: { path: /r/1 }, until: \"status == 'DONE'\" }\nrecords: rows\n"
    pages, _ = extract(
        tmp_path, inline, lambda r: httpx.Response(200, json={"status": "DONE", "rows": [{"x": 1}]})
    )
    assert pages[0].records == [{"x": 1}]


def test_poll_conditions_treat_absent_fields_as_undefined(tmp_path: Path) -> None:
    # UniProt-style: the status body is {"jobStatus": ...} until done, then a 303 to the results, so
    # the last poll body has no jobStatus at all. That must neither crash nor count as ready too early.
    state = {"polls": 0}

    def h(r: httpx.Request) -> httpx.Response:
        if r.method == "POST":
            return httpx.Response(200, json={"jobId": "j1"})
        if r.url.path == "/status/j1":
            state["polls"] += 1
            if state["polls"] < 3:
                return httpx.Response(200, json={"jobStatus": "RUNNING"})
            return httpx.Response(303, headers={"location": "https://api.test/results/j1"})
        if r.url.path == "/results/j1":
            return httpx.Response(200, json={"results": [{"from": "A"}, {"from": "B"}]})
        return httpx.Response(404)

    block = """\
type: report
steps:
  create: { request: { method: POST, path: /run }, extract: { job: jobId } }
  poll:
    request: { path: "/status/{{ steps.create.job }}" }
    until: "jobStatus == 'FINISHED' or results is defined"
    fail_if: "jobStatus == 'ERROR' or job.error.code == 1"
    interval: 1s
    timeout: 1m
records: results
"""
    pages, _ = extract(tmp_path, block, h)
    assert pages[0].records == [{"from": "A"}, {"from": "B"}] and state["polls"] == 3

    broken = block.replace("until: \"jobStatus == 'FINISHED' or results is defined\"", 'until: "results + 1"')
    with pytest.raises(SourceError, match="poll condition 'results \\+ 1' could not be evaluated"):
        extract(tmp_path, broken, lambda r: httpx.Response(200, json={"jobId": "j1", "results": []}))


def test_child_stream_per_parent(tmp_path: Path) -> None:
    # parent wiring is validated per source file (covered in test_preview_with_mock_transport);
    # here the extractor's per-parent fan-out is exercised directly
    block = "request: { path: '/item/{{ parent.id }}.json' }\nrecords: '$'"

    def h(r: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": int(r.url.path.split("/")[-1].split(".")[0]), "t": "x"})

    pages, seen = extract(tmp_path, block, h, parents=True, parent_records=[{"id": 1}, {"id": 2}, {"id": 3}])
    assert sorted(p.records[0]["id"] for p in pages) == [1, 2, 3] and len(seen) == 3


def test_conditional_not_modified_page(tmp_path: Path) -> None:
    pages, _ = extract(tmp_path, "request: { path: /x, conditional: etag }", lambda r: httpx.Response(304))
    assert pages[0].not_modified is False or pages[0].records == []


# ---------------------------------------------------------------- preview


def test_preview_with_mock_transport(make_project: Any) -> None:
    root = make_project(
        sources={
            "demo.yaml": """\
            spec_version: 1
            source: { name: demo, base_url: https://api.test }
            streams:
              ids: { request: { path: /ids }, records: '$', scalar_field: id }
              items:
                request: { path: "/items/{{ parent.id }}" }
                records: "$"
                parent: { stream: ids, key: id }
              byrepo:
                request: { path: "/r/{{ partition.repo }}" }
                matrix: { repo: [a, b] }
            """
        }
    )

    def h(r: httpx.Request) -> httpx.Response:
        if r.url.path == "/ids":
            return httpx.Response(200, json=[1, 2, 3])
        if r.url.path.startswith("/items/"):
            return httpx.Response(200, json={"id": r.url.path.rsplit("/", 1)[-1], "name": "n"})
        return httpx.Response(200, json=[{"repo": r.url.path.rsplit("/", 1)[-1]}])

    project = load_project(root, env={})
    transport = httpx.MockTransport(h)
    child = asyncio.run(preview(project, "demo.items", limit=2, transport=transport, env={}))
    assert [r["id"] for r in child.records] == ["1", "2"] and child.fields == ["id", "name"]
    part = asyncio.run(
        preview(project, "demo.byrepo", limit=5, partition={"repo": "b"}, transport=transport, env={})
    )
    assert part.records == [{"repo": "b"}] and part.partition == "repo=b" and part.partitions_available == 2
    from due.errors import ConfigError

    with pytest.raises(ConfigError, match="no partition matches"):
        asyncio.run(
            preview(project, "demo.byrepo", limit=1, partition={"repo": "zzz"}, transport=transport, env={})
        )
    with pytest.raises(ConfigError, match=r"source.stream"):
        asyncio.run(preview(project, "demo", limit=1, transport=transport, env={}))
    with pytest.raises(ConfigError, match="unknown stream"):
        asyncio.run(preview(project, "demo.nope", limit=1, transport=transport, env={}))


# ---------------------------------------------------------------- extras: lxml / excel / parquet


@pytest.fixture
def stdlib_xml(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force the core-install path (defusedxml/ElementTree) even when lxml is installed."""
    import importlib.util

    real = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util, "find_spec", lambda name, *a: None if name == "lxml" else real(name, *a)
    )


@pytest.mark.parametrize("engine", ["lxml", "stdlib"])
def test_xml_both_engines(engine: str, request: pytest.FixtureRequest) -> None:
    if engine == "stdlib":
        request.getfixturevalue("stdlib_xml")
    spec = m.Decode(format="xml", namespaces=NS, xml=m.XmlOptions(inherit_attributes=["time"]))
    out = rec(ECB, spec=spec, records="//e:Cube[@currency]")
    assert [r["currency"] for r in out] == ["USD", "JPY"] and all(r["time"] == "2026-11-27" for r in out)
    assert rec(b"<a><b>1</b></a>", spec=m.Decode(format="xml")) == [{"b": "1"}]
    with pytest.raises(DecodeError, match="invalid XML"):
        rec(b"<a>", spec=m.Decode(format="xml"))
    bad_xpath = "//[" if engine == "lxml" else "//e:Cube[@"
    with pytest.raises(DecodeError, match="invalid XPath"):
        rec(ECB, spec=m.Decode(format="xml", namespaces=NS), records=bad_xpath)


def test_lxml_text_results_and_entity_safety() -> None:
    assert rec(b"<a><b>x</b></a>", spec=m.Decode(format="xml"), records="//b/text()") == [{"value": "x"}]
    xxe = b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY e SYSTEM "file:///etc/passwd">]><r>&e;</r>'
    with pytest.raises(DecodeError, match="entity declarations are not allowed"):
        rec(xxe, spec=m.Decode(format="xml"))  # never resolved: documents declaring entities are refused


def test_excel_and_parquet(tmp_path: Path) -> None:
    import openpyxl
    import pyarrow as pa
    import pyarrow.parquet as pq

    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Data"
    sheet.append(["title row to skip"])
    sheet.append(["id", "name", None])
    sheet.append([1, "a", "x"])
    sheet.append([None, None, None])
    sheet.append([2, "b", None])
    xlsx = tmp_path / "f.xlsx"
    book.save(xlsx)
    spec = m.Decode(format="excel", sheet="Data", header_row=2)
    rows = list(decode_records(DecodeInput(xlsx, None, "f.xlsx"), spec, None, "v"))
    assert rows == [{"id": 1, "name": "a", "col_3": "x"}, {"id": 2, "name": "b", "col_3": None}]
    by_index = list(
        decode_records(
            DecodeInput(xlsx.read_bytes(), None, "f.xlsx"),
            m.Decode(format="auto", sheet=0, header_row=2),
            None,
            "v",
        )
    )
    assert len(by_index) == 2  # sniffed as excel from magic bytes + extension

    table = pa.table({"id": [1, 2], "name": ["a", "b"]})
    pq_file = tmp_path / "f.parquet"
    pq.write_table(table, pq_file)
    assert list(decode_records(DecodeInput(pq_file, None, "f.parquet"), D, None, "v")) == [
        {"id": 1, "name": "a"},
        {"id": 2, "name": "b"},
    ]
    assert rec(pq_file.read_bytes()) == [
        {"id": 1, "name": "a"},
        {"id": 2, "name": "b"},
    ]  # sniffed by PAR1 magic
