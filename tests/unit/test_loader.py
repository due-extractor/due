from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from due.errors import ConfigError
from due.spec import models as m
from due.spec.loader import builtin_defaults, env_overrides, load_project, load_source
from tests.conftest import MINIMAL_SOURCE, MakeProject

# ---------------------------------------------------------------- the frozen samples


@pytest.mark.parametrize("profile", ["dev", "cloud"])
def test_sample_project_loads(connectors_dir: Path, profile: str) -> None:
    p = load_project(connectors_dir, profile, env={})
    assert {"countries", "ecb", "github", "hackernews", "usgs", "wikipedia", "dneonline", "uniprot"} <= set(
        p.sources
    )
    assert len(p.sources) == 17
    usgs = p.sources["usgs"].streams["earthquakes"].spec
    assert isinstance(usgs.paginate, m.OffsetLimitPaginator)
    assert (usgs.paginate.start, usgs.paginate.offset_param) == (1, "offset")  # user + defaults
    assert usgs.incremental is not None and usgs.incremental.cursor_type == "epoch_ms"
    assert usgs.full_refresh is None  # incremental streams get no full_refresh default
    expected = ("parquet", "zstd") if profile == "cloud" else ("ndjson", "gzip")
    assert (usgs.destination.format, usgs.destination.compression) == expected
    gh = p.sources["github"]
    assert (
        isinstance(gh.spec.auth, m.BearerAuth) and gh.spec.auth.token == "${GITHUB_TOKEN:-}"
    )  # optional credential (C2)
    assert gh.streams["issues"].spec.primary_key == ["id"]
    assert gh.streams["issues"].spec.limits.max_requests == 5000  # source limits cascade


def test_sample_integrity_defaults(connectors_dir: Path) -> None:
    p = load_project(connectors_dir, "dev", env={})
    stories = p.sources["hackernews"].streams["stories"].spec
    assert stories.integrity.min_records == m.MinRecords(value=1, action="fail")  # full-refresh default
    assert stories.integrity.volume_collapse is not None
    countries = p.sources["countries"].streams["countries"].spec
    assert countries.integrity.min_records == m.MinRecords(value=200, action="fail")
    assert countries.integrity.volume_collapse == m.VolumeCollapse(
        lookback_runs=7, min_ratio=0.9, action="warn"
    )
    issues = p.sources["github"].streams["issues"].spec
    assert issues.integrity.min_records is None  # incremental: empty windows are normal


def test_defaults_cover_every_project_field() -> None:
    d = builtin_defaults()
    missing = set(m.Project.model_fields) - set(d["project"]) - {"spec_version", "name"}
    assert not missing


# ---------------------------------------------------------------- layering


def test_profile_env_and_origins(make_project: MakeProject) -> None:
    root = make_project(
        """
        spec_version: 1
        name: layered
        default_profile: dev
        run: { max_concurrency: 3 }
        profiles:
          dev: { destination: { format: csv } }
          prod: { destination: { url: "s3://b/raw", format: parquet } }
        """,
        {"demo.yaml": MINIMAL_SOURCE},
    )
    dev = load_project(root, env={"DUE__RUN__MAX_CONCURRENCY": "9"})
    assert dev.profile == "dev" and dev.project.run.max_concurrency == 9
    assert dev.origins[("run", "max_concurrency")] == "env"
    stream = dev.sources["demo"].streams["items"]
    assert stream.spec.destination.format == "csv"
    assert stream.origins[("destination", "format")] == "profile:dev"
    assert stream.origins[("request", "method")] == "defaults"
    prod = load_project(root, "prod", env={"DUE__DESTINATION__FORMAT": "avro"})
    s = prod.sources["demo"].streams["items"]
    assert (s.spec.destination.url, s.spec.destination.format) == ("s3://b/raw", "avro")
    assert s.origins[("destination", "format")] == "env"
    via_env = load_project(root, env={"DUE_PROFILE": "prod"})
    assert via_env.profile == "prod"


def test_env_overrides_parse_yaml_values() -> None:
    assert env_overrides({"DUE__A__B": "3", "DUE__C": "true", "OTHER": "x", "DUE__": "y"}) == {
        "a": {"b": 3},
        "c": True,
    }


def test_source_defaults_block_and_network_inheritance(make_project: MakeProject) -> None:
    root = make_project(
        "spec_version: 1\nname: t\nnetwork: { proxy: http://proxy.test:8080, verify: false }\n",
        {
            "demo.yaml": """\
            spec_version: 1
            source:
              name: demo
              base_url: https://example.test/
              network: { verify: true }
            defaults:
              primary_key: id
            streams:
              a: { request: { path: /a } }
              b: { request: { path: /b }, primary_key: [x, y] }
            """
        },
    )
    p = load_project(root, env={})
    src = p.sources["demo"]
    assert src.spec.base_url == "https://example.test"
    assert src.spec.network.proxy == "http://proxy.test:8080" and src.spec.network.verify is True
    assert src.origins[("network", "proxy")] == "project"
    assert src.streams["a"].spec.primary_key == ["id"]
    assert src.streams["b"].spec.primary_key == ["x", "y"]


def test_variant_defaults_auth_and_paginators(make_project: MakeProject) -> None:
    root = make_project(
        sources={
            "demo.yaml": """\
            spec_version: 1
            source:
              name: demo
              base_url: https://example.test
              auth: { type: api_key, value: "${KEY}" }
            streams:
              pages:
                request: { path: /p }
                paginate: { type: page_number, size: 50, total_pages_path: meta.pages }
              windows:
                request: { path: /w }
                incremental: { cursor_field: ts, param: since }
                paginate: { type: time_window, window_size: 1d, inner: { type: cursor, cursor_path: next } }
            """
        }
    )
    p = load_project(root, env={})
    auth = p.sources["demo"].spec.auth
    assert isinstance(auth, m.ApiKeyAuth) and (auth.in_, auth.name) == ("header", "X-API-Key")
    pages = p.sources["demo"].streams["pages"].spec
    assert isinstance(pages.paginate, m.PageNumberPaginator) and pages.paginate.param == "page"
    assert pages.integrity.reconcile_total is not None  # auto-enabled by total_pages_path
    windows = p.sources["demo"].streams["windows"].spec
    assert isinstance(windows.paginate, m.TimeWindowPaginator)
    assert isinstance(windows.paginate.inner, m.CursorPaginator) and windows.paginate.inner.param == "cursor"
    assert windows.incremental is not None and windows.incremental.lookback == timedelta(hours=1)


def test_report_chain_graphql_soap_streams(make_project: MakeProject) -> None:
    root = make_project(
        sources={
            "demo.yaml": """\
            spec_version: 1
            source:
              name: demo
              base_url: https://example.test
              auth:
                type: chain
                steps:
                  login: { request: { method: POST, path: /login, json: { u: "${U}" } } }
                apply: { header: Authorization, value: "Bearer {{ steps.login.token }}" }
            streams:
              report:
                type: report
                steps:
                  create: { request: { method: POST, path: /reports }, extract: { id: id } }
                  poll: { request: { path: "/reports/{{ steps.create.id }}" }, until: "status == 'DONE'" }
                  download: { request: { url: "{{ steps.poll.url }}" } }
                decode: { format: csv, archive: gzip }
              gql:
                type: graphql
                graphql: { endpoint: /graphql, query: "{ x }" }
                records: data.x
              calc:
                type: soap
                soap: { endpoint: /calc.asmx, action: Add, envelope: "<x/>" }
                decode: { format: xml, namespaces: { t: "http://tempuri.org/" } }
            """
        }
    )
    p = load_project(root, env={})
    auth = p.sources["demo"].spec.auth
    assert isinstance(auth, m.ChainAuth) and auth.refresh_on == [401]
    assert auth.steps["login"].request.method == "POST"
    report = p.sources["demo"].streams["report"].spec
    assert report.steps is not None and report.steps.poll is not None
    assert report.steps.poll.interval == timedelta(seconds=10) and report.steps.poll.request.method == "GET"
    assert p.sources["demo"].streams["calc"].spec.soap.version == "1.1"  # type: ignore[union-attr]


def test_single_source_file_without_project(tmp_path: Path) -> None:
    f = tmp_path / "s.yaml"
    f.write_text(MINIMAL_SOURCE, encoding="utf-8")
    src, issues = load_source(f)
    assert src is not None and not issues
    assert src.streams["items"].spec.destination.url == "file://./lake"


# ---------------------------------------------------------------- errors


def _errors(root: Path) -> str:
    with pytest.raises(ConfigError) as exc:
        load_project(root, env={})
    return exc.value.summary()


def _source(stream_body: str, source_extra: str = "") -> dict[str, str]:
    return {
        "demo.yaml": "spec_version: 1\nsource:\n  name: demo\n  base_url: https://example.test\n"
        + source_extra
        + "streams:\n  items:\n"
        + "".join(f"    {line}\n" for line in stream_body.strip().splitlines())
    }


@pytest.mark.parametrize(
    ("stream", "expected"),
    [
        ("request: { path: /x }\nprimery_key: id", "unknown key 'primery_key'; did you mean 'primary_key'?"),
        ("request: { path: /x }\npaginate: { type: offset_limit, limt: 5 }", "did you mean 'limit'?"),
        ("request: { path: /x }\npaginate: { type: pages }", "unknown type 'pages'"),
        ("request: { path: /x }\nincremental: { param: since }", "missing required key 'cursor_field'"),
        ("request: { path: /x }\nincremental: { cursor_field: t }\nfull_refresh: { grain: day }", "not both"),
        ("request: { path: /x }\ndeletes: { every: 1d }", "needs 'primary_key'"),
        ("type: report", "requires a 'steps' block"),
        ("type: graphql", "requires a 'graphql' block"),
        ("records: x", "requires a 'request' block"),
        ("request: { path: '/x/{{ secret }}' }", "unknown template variable 'secret'"),
        ("request: { path: /x }\nparent: { stream: nope, key: id }", "unknown stream 'nope'"),
        ("request: { path: /x }\nparent: { stream: items, key: id }", "cannot reference itself"),
        ("request: { path: /x }\ndestination: { url: 'ftp://x' }", "destination url must start with"),
        ("request: { path: /x }\ndestination: { compression: snappy }", "only available for parquet"),
        ("request: { path: /x }\nmatrix: { repo: [] }", "at least one value"),
        ("request: { path: /x }\nmatrix: { a: [1] }\nmatrix_from: { stream: items, field: id }", "not both"),
        ("request: { path: /x }\ndecode: { format: hook }", "requires decode.hook"),
        ("request: { path: /x }\ndecode: { format: hook, hook: bad }", "module.path:function"),
        (
            "request: { path: /x, json: 1 }\npaginate: { type: hook, hook: 'hooks.h:nxt' }",
            "hook module not found",
        ),
        ("request: { path: /x }\nincremental: { cursor_field: t, lookback: forever }", "invalid duration"),
    ],
)
def test_stream_errors(make_project: MakeProject, stream: str, expected: str) -> None:
    summary = _errors(make_project(sources=_source(stream)))
    assert expected in summary, summary


def test_error_points_to_file_and_line(make_project: MakeProject) -> None:
    summary = _errors(make_project(sources=_source("request: { path: /x }\nprimery_key: id")))
    assert "demo.yaml:8  streams.items.primery_key" in summary  # line of the offending key


@pytest.mark.parametrize(
    ("source_extra", "expected"),
    [
        ("  auth: { type: bearer, token: abc }\n", "literal secret values are not allowed"),
        ("  auth: { type: bearer }\n", "missing required key 'token'"),
        ("  base_url_typo: x\n", "unknown key 'base_url_typo'"),
        ("  auth: { type: api_key, value: '${vault:x}' }\n", "unknown secret provider 'vault'"),
        ("  retry: { max_attempts: 0 }\n", "greater than or equal to 1"),
    ],
)
def test_source_errors(make_project: MakeProject, source_extra: str, expected: str) -> None:
    summary = _errors(make_project(sources=_source("request: { path: /x }", source_extra)))
    assert expected in summary, summary


def test_literal_secrets_can_be_allowed(make_project: MakeProject) -> None:
    root = make_project(sources=_source("request: { path: /x }", "  auth: { type: bearer, token: abc }\n"))
    p = load_project(root, env={}, allow_literal_secrets=True)
    assert isinstance(p.sources["demo"].spec.auth, m.BearerAuth)


@pytest.mark.parametrize(
    ("project", "expected"),
    [
        ("spec_version: 1\nname: Bad Name\n", "should match pattern"),
        ("spec_version: 2\nname: t\n", "Input should be 1"),
        ("spec_version: 1\nname: t\nprofiles: { dev: { name: x } }\n", "'name' cannot be set per profile"),
        (
            "spec_version: 1\nname: t\nalerts: { channels: { s: { type: slack, webhook: '${W}' } }, "
            "rules: [ { on: [run.exploded], channels: [s] } ] }\n",
            "unknown event(s) ['run.exploded']",
        ),
        (
            "spec_version: 1\nname: t\nalerts: { rules: [ { on: [run.failed], channels: [nope] } ] }\n",
            "undefined channel(s) ['nope']",
        ),
        ("spec_version: 1\nname: t\nui: { port: 70000 }\n", "less than or equal to 65535"),
    ],
)
def test_project_errors(make_project: MakeProject, project: str, expected: str) -> None:
    summary = _errors(make_project(project, {"demo.yaml": MINIMAL_SOURCE}))
    assert expected in summary, summary


def test_unknown_profile_and_missing_project(make_project: MakeProject, tmp_path: Path) -> None:
    root = make_project("spec_version: 1\nname: t\nprofiles: { dev: {} }\n", {"demo.yaml": MINIMAL_SOURCE})
    with pytest.raises(ConfigError, match="profile 'prod' is not defined"):
        load_project(root, "prod", env={})
    with pytest.raises(ConfigError, match=r"no due_project\.yaml"):
        load_project(tmp_path / "nowhere", env={})


def test_duplicate_source_names_and_bad_stream_name(make_project: MakeProject) -> None:
    root = make_project(sources={"a.yaml": MINIMAL_SOURCE, "b.yaml": MINIMAL_SOURCE})
    assert "duplicate source name 'demo'" in _errors(root)
    bad = MINIMAL_SOURCE.replace("  items:", "  Items:")
    root2 = make_project(sources={"a.yaml": bad, "b.yaml": MINIMAL_SOURCE.replace("demo", "other")})
    assert "invalid stream name 'Items'" in _errors(root2)


def test_parent_cycle_is_detected(make_project: MakeProject) -> None:
    root = make_project(
        sources={
            "demo.yaml": """\
            spec_version: 1
            source: { name: demo, base_url: https://example.test }
            streams:
              a: { request: { path: /a }, parent: { stream: b, key: id } }
              b: { request: { path: /b }, parent: { stream: a, key: id } }
            """
        }
    )
    assert "parent chain forms a cycle" in _errors(root)


def test_hook_present_passes(make_project: MakeProject) -> None:
    root = make_project(
        sources=_source("request: { path: /x }\npaginate: { type: hook, hook: 'hooks.h:nxt' }"),
        hooks={"h.py": "def nxt(prev, page, ctx):\n    return None\n"},
    )
    assert load_project(root, env={}).sources["demo"]


def test_no_sources_is_a_warning(make_project: MakeProject) -> None:
    p = load_project(make_project(), env={})
    assert not p.sources and any(w.severity == "warning" for w in p.warnings)
