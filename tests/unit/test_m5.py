"""M5: extraction integrity checks (SPEC §3.8, LLD §4.8) and PII detection (SPEC §3.7)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from due.http import FakeClock
from due.integrity import CheckResult, PiiGuard, PiiPolicy, UnitStats, evaluate
from due.integrity.pii import detect
from due.spec import models as m
from tests.unit.test_m4 import T0, L, project_yaml, rows, run, source, store_of

# ---------------------------------------------------------------- checks (pure)


def _integrity(**checks: Any) -> m.Integrity:
    return m.Integrity.model_validate(checks)


def _status(results: list[CheckResult]) -> dict[str, str]:
    return {r.check: r.status for r in results}


def test_reconcile_total_records_pages_tolerance_and_skip() -> None:
    spec = _integrity(reconcile_total={"path": None, "tolerance": 0, "action": "fail"})
    ok = evaluate(spec, UnitStats(fetched=10, rejected=0, pages=2, reported_records=10))
    assert _status(ok) == {"reconcile_total": "pass"}
    short = evaluate(spec, UnitStats(fetched=9, rejected=0, pages=2, reported_records=10))[0]
    assert short.status == "fail" and short.event == "integrity.failed" and "reported 10" in short.message
    pages = evaluate(spec, UnitStats(fetched=50, rejected=0, pages=4, reported_pages=5))[0]
    assert pages.status == "fail" and "4 pages" in pages.message
    assert evaluate(spec, UnitStats(fetched=9, rejected=0, pages=1))[0].status == "skipped"
    lenient = _integrity(reconcile_total={"path": "t", "tolerance": 1, "action": "warn"})
    assert (
        evaluate(lenient, UnitStats(fetched=9, rejected=0, pages=1, reported_records=10))[0].status == "pass"
    )
    warn = evaluate(lenient, UnitStats(fetched=7, rejected=0, pages=1, reported_records=10))[0]
    assert warn.status == "warn" and warn.event == "integrity.warned"


def test_min_records_volume_collapse_and_rejected_ratio() -> None:
    spec = _integrity(
        min_records={"value": 1, "action": "fail"},
        volume_collapse={"lookback_runs": 3, "min_ratio": 0.5, "action": "warn"},
        max_rejected_ratio={"value": 0.1, "action": "fail"},
    )
    empty = _status(evaluate(spec, UnitStats(fetched=0, rejected=0, pages=1, history=[100, 100])))
    assert empty == {"min_records": "fail", "volume_collapse": "skipped", "max_rejected_ratio": "pass"}
    collapsed = evaluate(spec, UnitStats(fetched=40, rejected=0, pages=1, history=[10, 100, 90, 110]))
    vol = next(r for r in collapsed if r.check == "volume_collapse")
    assert vol.status == "warn" and vol.event == "volume.collapsed" and vol.expected == 100
    assert (
        _status(evaluate(spec, UnitStats(fetched=60, rejected=0, pages=1, history=[100, 90, 110])))[
            "volume_collapse"
        ]
        == "pass"
    )
    bad = next(
        r
        for r in evaluate(spec, UnitStats(fetched=10, rejected=2, pages=1))
        if r.check == "max_rejected_ratio"
    )
    assert bad.status == "fail" and bad.event == "records.rejected" and "_rejected/" in bad.message
    # 304 Not Modified: nothing was counted, so only the rejected ratio applies
    assert _status(evaluate(spec, UnitStats(fetched=0, rejected=0, pages=1, not_modified=True))) == {
        "max_rejected_ratio": "pass"
    }


# ---------------------------------------------------------------- PII detectors (pure)


@pytest.mark.parametrize(
    ("value", "found"),
    [
        ("alice@example.com", "email"),
        ("contact me at bob.smith@mail.example.org today", "email"),
        ("+1 (415) 555-0132", "phone"),
        ("+447911123456", "phone"),
        ("4111 1111 1111 1111", "card"),
        ("5500-0000-0000-0004", "card"),
        ("token ghp_" + "a" * 36, "token"),
        (
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
            "token",
        ),
        ("AKIA" + "ABCDEFGHIJKLMNOP", "token"),
        ("192.168.10.20", "ip"),
        ("2001:db8::8a2e:370:7334", "ip"),
        # not PII: IDs, dates, timestamps, versions, plain numbers
        ("1234567890", None),
        ("1764307375000", None),
        ("2026-11-28", None),
        ("2026-11-28T05:22:55Z", None),
        ("4111111111111112", None),  # fails Luhn
        ("1.2.3", None),
        ("us7000r1jd", None),
        ("v2.14.3", None),
        (
            "https://apod.nasa.gov/wp-content/themes/nasa-child/assets/images/nasa-logo@2x.png",
            None,
        ),  # found live
        ("see icon@3x.webp", None),
        ("mailto:help@example.org", "email"),
        ("https://x.org/a and then a@b.co", "email"),
    ],
)
def test_detectors(value: str, found: str | None) -> None:
    assert detect(value, ("email", "token", "phone", "card", "ip")) == found


def test_guard_flags_fields_raises_events_and_protects_consistently() -> None:
    guard = PiiGuard(
        PiiPolicy({"note": "allow", "secret": "drop"}, "salt"), ("email", "phone"), "hash", frozenset({"id"})
    )
    first = guard.apply({"id": 1, "user": {"mail": "a@b.co", "name": "Ann"}, "note": "x@y.co", "secret": "s",
                         "tags": ["ok", "c@d.co"]})  # fmt: skip
    assert len(first["user"]["mail"]) == 64 and first["user"]["name"] == "Ann"
    assert first["note"] == "x@y.co" and "secret" not in first  # explicit rules win over detection
    assert first["tags"][0] == "ok" and len(first["tags"][1]) == 64
    second = guard.apply({"id": 2, "user": {"mail": "not-an-email"}})
    assert len(second["user"]["mail"]) == 64  # a flagged field stays protected for the rest of the unit
    assert [(e["field"], e["detector"]) for e in guard.events] == [
        ("user.mail", "email"),
        ("tags[]", "email"),
    ]
    assert guard.hashed


def test_guard_never_masks_or_drops_key_fields() -> None:
    guard = PiiGuard(PiiPolicy({}, "s"), ("email",), "mask", frozenset({"email"}))
    out = guard.apply({"email": "pk@example.com", "other": "o@example.com"})
    assert len(out["email"]) == 64  # mask would collapse distinct keys, so the key is hashed instead
    assert out["other"].endswith(".com") and out["other"].startswith("*")
    drop = PiiGuard(PiiPolicy({}, "s"), ("email",), "drop")
    assert drop.apply({"e": "q@example.com", "keep": 1}) == {"keep": 1}


# ---------------------------------------------------------------- end to end

PAGED = (
    "request: { path: /x }\nprimary_key: id\nrecords: items\n"
    "paginate: { type: offset_limit, offset_param: offset, limit_param: limit, limit: 2, total_path: total }"
)


def _paged(total: int, items: list[dict[str, Any]]) -> Any:
    def api(r: httpx.Request) -> httpx.Response:
        offset = int(r.url.params.get("offset", 0))
        return httpx.Response(200, json={"total": total, "items": items[offset : offset + 2]})

    return api


def _summary(root: Any, run_id: str) -> dict[str, Any]:
    raw = store_of(root).read_json(f"_due/runs/{run_id}.json")[0]
    assert isinstance(raw, dict)
    return raw


def test_reconcile_failure_blocks_commit_and_keeps_previous_data(make_project: Any) -> None:
    root = make_project(project_yaml(), {"demo.yaml": source(PAGED)})
    clock = FakeClock()
    good = run(root, _paged(3, [{"id": 1}, {"id": 2}, {"id": 3}]), clock, now=T0)
    unit = good.units[0]
    assert unit.status == "committed" and unit.integrity[0]["check"] == "reconcile_total"  # auto-enabled
    s = store_of(root)
    state_before = s.read_json(L.state(None))[0]
    bad = run(root, _paged(5, [{"id": 9}, {"id": 8}, {"id": 7}]), clock, now=T0)  # API says 5, sends 3
    failed = bad.units[0]
    assert failed.status == "failed" and "reconcile_total" in str(failed.error) and bad.exit_code == 1
    assert sorted(r["id"] for r in rows(s)) == [1, 2, 3]  # previous data stays current
    assert s.read_json(L.state(None))[0] == state_before  # state didn't move
    assert s.list_files(f"{L.meta}/staging") == [] and not s.exists(L.manifest(str(failed.attempt)))
    summary = _summary(root, bad.run_id)
    assert summary["units"][0]["events"][0]["event"] == "integrity.failed"


def test_warn_commits_and_records_the_event(make_project: Any) -> None:
    body = PAGED + "\nintegrity: { reconcile_total: { action: warn } }"
    root = make_project(project_yaml(), {"demo.yaml": source(body)})
    result = run(root, _paged(4, [{"id": 1}, {"id": 2}, {"id": 3}]), FakeClock(), now=T0)
    unit = result.units[0]
    assert unit.status == "committed" and unit.integrity[0]["status"] == "warn" and result.exit_code == 0
    manifest = store_of(root).read_json(L.manifest(str(unit.attempt)))[0]
    assert manifest["integrity"][0]["observed"] == 3 and manifest["integrity"][0]["expected"] == 4


def test_full_refresh_empty_result_fails_by_default(make_project: Any) -> None:
    root = make_project(project_yaml(), {"demo.yaml": source("request: { path: /x }\nprimary_key: id")})
    result = run(root, lambda r: httpx.Response(200, json=[]), FakeClock(), now=T0)
    assert result.units[0].status == "failed" and "min_records" in str(result.units[0].error)


def test_volume_collapse_uses_history_kept_in_state(make_project: Any) -> None:
    root = make_project(project_yaml(), {"demo.yaml": source("request: { path: /x }\nprimary_key: id")})
    clock = FakeClock()
    for _ in range(4):  # three runs of history, then the fourth is judged
        result = run(root, lambda r: httpx.Response(200, json=[{"id": i} for i in range(100)]), clock, now=T0)
    assert result.units[0].integrity[1] == {
        "check": "volume_collapse",
        "status": "pass",
        "observed": 100,
        "expected": 100,
    }
    dropped = run(root, lambda r: httpx.Response(200, json=[{"id": 1}, {"id": 2}]), clock, now=T0)
    unit = dropped.units[0]
    assert unit.status == "committed"  # default action for volume_collapse is warn
    assert any(e["event"] == "volume.collapsed" for e in unit.events)
    history = store_of(root).read_json(L.state(None))[0]["history"]
    assert [h["fetched"] for h in history] == [100, 100, 100, 100, 2]  # every committed attempt (LLD §4.8)


def test_pii_detection_end_to_end(make_project: Any) -> None:
    yaml = project_yaml().replace(
        "pii: { detect: [] }", "pii: { detect: [email, token], salt: '${PII_SALT:-pepper-for-tests}' }"
    )
    root = make_project(yaml, {"demo.yaml": source("request: { path: /x }\nprimary_key: id")})
    api = lambda r: httpx.Response(200, json=[{"id": 1, "mail": "a@b.co", "ok": "plain"}])  # noqa: E731
    result = run(root, api, FakeClock(), now=T0)
    unit = result.units[0]
    landed = rows(store_of(root))[0]
    assert landed["ok"] == "plain" and landed["mail"] != "a@b.co" and len(landed["mail"]) == 64
    assert unit.events == [{"event": "pii.detected", "field": "mail", "detector": "email", "action": "hash"}]
    assert "a@b.co" not in json.dumps(_summary(root, result.run_id))
    assert not result.warnings  # the 0.3 "arrives in 0.5" warning is gone


def test_hashing_without_a_salt_is_reported(make_project: Any) -> None:
    yaml = project_yaml().replace("pii: { detect: [] }", "pii: { detect: [email] }")
    root = make_project(yaml, {"demo.yaml": source("request: { path: /x }\nprimary_key: id")})
    result = run(root, lambda r: httpx.Response(200, json=[{"id": 1, "m": "x@y.co"}]), FakeClock(), now=T0)
    assert any(e["event"] == "pii.unsalted" for e in result.units[0].events)


def test_cli_shows_integrity_and_pii_events(make_project: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    import due.run.runner as runner_mod
    from due.cli import main as cli_main
    from due.cli.main import app

    yaml = project_yaml().replace(
        "pii: { detect: [] }", "pii: { detect: [email], salt: '${S:-salt-for-tests}' }"
    )
    root = make_project(yaml, {"demo.yaml": source("request: { path: /x }\nprimary_key: id")})
    real = runner_mod.run_project
    api = httpx.MockTransport(lambda r: httpx.Response(200, json=[{"id": 1, "m": "x@y.co"}]))

    async def fake(project: Any, selection: Any = None, **kw: Any) -> Any:
        return await real(project, selection, env={}, transport=api, **kw)

    monkeypatch.setattr(runner_mod, "run_project", fake)
    monkeypatch.setattr(cli_main.out, "width", 220)
    shown = CliRunner().invoke(app, ["run", "-C", str(root)])
    assert shown.exit_code == 0, shown.stdout
    assert "pii.detected" in shown.stdout and "field 'm'" in shown.stdout
    empty = httpx.MockTransport(lambda r: httpx.Response(200, json=[]))

    async def fake_empty(project: Any, selection: Any = None, **kw: Any) -> Any:
        return await real(project, selection, env={}, transport=empty, **kw)

    monkeypatch.setattr(runner_mod, "run_project", fake_empty)
    blocked = CliRunner().invoke(app, ["run", "-C", str(root)])
    assert blocked.exit_code == 1 and "min_records" in blocked.stdout + str(blocked.stderr)
