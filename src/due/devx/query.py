"""`due query "SQL"`: DuckDB over the lake (extra: query). LLD §7, plan G2/G5.

Views (only *current* attempts, never superseded or staged data):
- `<source>__<stream>`: every current attempt of the stream (all windows), tombstones included.
- `<source>__<stream>__latest`: incremental streams → newest version per primary key
  (highest `_due_cursor`, then `_due_extracted_at`), deleted keys excluded; full-refresh streams →
  the rows of the most recent window.
With `--latest`, the plain `<source>__<stream>` names point at the latest views.
Cloud lakes are read by downloading the current files to a temporary folder first.
"""

from __future__ import annotations

import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from due.errors import ConfigError, Issue, MissingExtra
from due.lake.layout import StreamLayout
from due.lake.store import LocalStore, Store
from due.run.runner import Lakes, project_resolver
from due.spec import models as m
from due.spec.loader import LoadedProject


def current_files(store: Store, layout: StreamLayout) -> list[str]:
    """Part files of every current attempt (all windows and partitions) of one stream."""
    files: list[str] = []
    for part in store.list_dir(f"{layout.meta}/current"):
        for name in store.list_dir(f"{layout.meta}/current/{part}"):
            pointer, _ = store.read_json(f"{layout.meta}/current/{part}/{name}")
            if isinstance(pointer, dict):
                files += [
                    f
                    for f in store.list_files(str(pointer["path"]))
                    if "/part-" in f or f.rsplit("/", 1)[-1].startswith("part-")
                ]
    return sorted(files)


def _ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _column(path: str) -> str:
    return ".".join(_ident(p) for p in path.split("."))


def _reader(paths: list[Path]) -> tuple[str, bool]:
    """(DuckDB table function over the files, needs_arrow) by file extension."""
    listing = "[" + ", ".join("'" + p.as_posix().replace("'", "''") + "'" for p in paths) + "]"
    name = paths[0].name
    if ".parquet" in name:
        return f"read_parquet({listing}, union_by_name = true)", False
    if ".csv" in name:
        return f"read_csv_auto({listing}, union_by_name = true)", False
    if ".avro" in name:
        return "", True
    return f"read_json_auto({listing}, format = 'newline_delimited', union_by_name = true)", False


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[tuple[Any, ...]]
    views: list[str] = field(default_factory=list)


def _connect() -> Any:
    try:
        import duckdb
    except ImportError as exc:
        raise MissingExtra("query", "due query (DuckDB)") from exc
    # UTC, like the lake: the same query prints the same timestamps on every machine
    return duckdb.connect(database=":memory:", config={"TimeZone": "UTC"})


def build_views(project: LoadedProject, con: Any, scratch: Path, latest_default: bool = False) -> list[str]:
    lakes = Lakes(project, project_resolver(project))
    views: list[str] = []
    for src_name, src in project.sources.items():
        for stream_name, eff in src.streams.items():
            stream = eff.spec
            store = lakes.for_stream(src_name, stream_name)
            layout = StreamLayout(src_name, stream_name)
            files = current_files(store, layout)
            if not files:
                continue
            if isinstance(store, LocalStore):
                paths = [store.root / f for f in files]
            else:
                paths = []
                for f in files:
                    local = scratch / f
                    local.parent.mkdir(parents=True, exist_ok=True)
                    local.write_bytes(store.read_bytes(f) or b"")
                    paths.append(local)
            base = f"{src_name}__{stream_name}"
            reader, arrow = _reader(paths)
            if arrow:
                import fastavro
                import pyarrow as pa

                rows = []
                for p in paths:
                    with p.open("rb") as handle:
                        rows += list(fastavro.reader(handle))
                con.register(f"{base}__avro", pa.Table.from_pylist(rows))
                reader = f"{_ident(base + '__avro')}"
            raw_name = f"{base}__all" if latest_default else base
            # identifiers go through _ident() and file paths are quote-escaped (bandit B608)
            con.execute(f"CREATE VIEW {_ident(raw_name)} AS SELECT * FROM {reader}")  # nosec B608
            latest_sql = _latest_sql(stream, raw_name)
            con.execute(f"CREATE VIEW {_ident(base + '__latest')} AS {latest_sql}")  # nosec B608
            if latest_default:
                latest_view = _ident(base + "__latest")
                con.execute(f"CREATE VIEW {_ident(base)} AS SELECT * FROM {latest_view}")  # nosec B608
            views += [base, f"{base}__latest"] + ([raw_name] if latest_default else [])
    return views


def _latest_sql(stream: m.Stream, base: str) -> str:
    p = stream.destination.metadata_prefix
    table = _ident(base)
    if stream.incremental is not None and stream.primary_key:
        keys = ", ".join(_column(k) for k in stream.primary_key)
        # every name below is quoted by _ident() / _column() (bandit B608)
        return (
            "SELECT * EXCLUDE (__due_rank) FROM "  # nosec B608
            f"(SELECT *, row_number() OVER (PARTITION BY {keys} "
            f"ORDER BY {_ident(p + 'cursor')} DESC NULLS LAST, {_ident(p + 'extracted_at')} DESC) "
            "AS __due_rank "
            f"FROM {table}) WHERE __due_rank = 1 AND coalesce({_ident(p + 'op')}, '') <> 'delete'"
        )
    window = _ident(p + "window")
    return (
        f"SELECT * FROM {table} WHERE {window} = (SELECT {window} FROM {table} "  # nosec B608
        f"ORDER BY {_ident(p + 'extracted_at')} DESC LIMIT 1)"
    )


def run_query(project: LoadedProject, sql: str, *, latest: bool = False) -> QueryResult:
    con = _connect()
    with tempfile.TemporaryDirectory(prefix="due-query-") as tmp:
        views = build_views(project, con, Path(tmp), latest)
        if not views:
            raise ConfigError([Issue("the lake has no committed data yet; run `due run` first")])
        try:  # fetching converts values too, and can fail (e.g. a missing optional module)
            cursor = con.execute(sql)
            columns = [d[0] for d in cursor.description] if cursor.description else []
            rows = cursor.fetchall() if cursor.description else []
        except Exception as exc:  # DuckDB raises its own error classes
            raise ConfigError([Issue(f"query failed: {exc}; views: {', '.join(sorted(views))}")]) from exc
    con.close()
    return QueryResult(columns, rows, views)
