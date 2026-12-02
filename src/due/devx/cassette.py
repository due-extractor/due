"""`due test record|replay` (plan §4.8): record a connector's real responses once, replay them
offline in CI with assertions. This is the fix for extraction scripts having no tests.

A cassette (`tests/cassettes/<source>.<stream>.json`) holds the HTTP interactions, with every
credential redacted (secret headers, secret query parameters and any resolved `${…}` value wherever
it appears), plus the expectations: record and page counts, first and last keys, the fields seen,
key and cursor presence, and the integrity checks that can run from a sample.
"""

from __future__ import annotations

import base64
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from due import __version__
from due.devx.inspect import Sample, sample
from due.errors import ConfigError, Issue
from due.integrity import UnitStats, evaluate
from due.run.records import MISSING, get_path, record_key
from due.secrets.refs import find_refs
from due.spec.loader import LoadedProject, builtin_defaults

FORMAT = 1
REPLAY_SECRET = "due-replay"


def _settings() -> dict[str, Any]:
    devx: dict[str, Any] = builtin_defaults()["internal"]["devx"]
    return devx


def cassette_path(project: LoadedProject, selection: str) -> Path:
    return project.root / str(_settings()["cassette_dir"]) / f"{selection}.json"


# ---------------------------------------------------------------- redaction


def _redact_text(text: str, secrets: list[str]) -> str:
    mark = str(_settings()["redacted"])
    for value in sorted(secrets, key=len, reverse=True):
        if value:
            text = text.replace(value, mark)
    return text


def normalise_url(url: str, secrets: list[str]) -> str:
    """Secret query parameters (by name or by value) become `<redacted>`; parameters are sorted."""
    parts = urlsplit(url)
    names = {str(n) for n in _settings()["secret_params"]}
    mark = str(_settings()["redacted"])
    query = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key.lower() in names or (value and value in secrets):
            value = mark
        query.append((key, value))
    clean = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(sorted(query)), ""))
    return _redact_text(clean, secrets)


def _body_text(content: bytes) -> tuple[str, str]:
    try:
        return "text", content.decode("utf-8")
    except UnicodeDecodeError:
        return "base64", base64.b64encode(content).decode("ascii")


class Recorder(httpx.AsyncBaseTransport):
    def __init__(self, inner: httpx.AsyncBaseTransport | None = None) -> None:
        self.inner = inner or httpx.AsyncHTTPTransport()
        self.interactions: list[dict[str, Any]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await request.aread()  # a followed redirect arrives with a streamed body; read it to record it
        response = await self.inner.handle_async_request(request)
        content = await response.aread()
        kind, body = _body_text(content)
        self.interactions.append(
            {
                "request": {
                    "method": request.method,
                    "url": str(request.url),
                    "body": request.content.decode("utf-8", "replace"),
                },
                "response": {
                    "status": response.status_code,
                    "headers": dict(response.headers),
                    "encoding": kind,
                    "body": body,
                },
            }
        )
        plain = [
            (k, v)
            for k, v in response.headers.multi_items()
            if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")
        ]  # body is decoded
        return httpx.Response(response.status_code, headers=plain, content=content, request=request)

    async def aclose(self) -> None:
        await self.inner.aclose()


def _redact_interactions(interactions: list[dict[str, Any]], secrets: list[str]) -> list[dict[str, Any]]:
    secret_headers = {str(h) for h in _settings()["secret_headers"]}
    mark = str(_settings()["redacted"])
    out = []
    for item in interactions:
        req, res = dict(item["request"]), dict(item["response"])
        req["url"] = normalise_url(req["url"], secrets)
        req["body"] = _redact_text(req["body"], secrets)
        headers = {}
        for name, value in res["headers"].items():
            if name.lower() in ("set-cookie", *secret_headers):
                value = mark
            elif name.lower() in ("content-encoding", "transfer-encoding", "content-length"):
                continue  # the stored body is already decoded
            headers[name] = _redact_text(value, secrets)
        res["headers"] = headers
        if res["encoding"] == "text":
            res["body"] = _redact_text(res["body"], secrets)
        out.append({"request": req, "response": res})
    return out


# ---------------------------------------------------------------- expectations


def expectations(project: LoadedProject, taken: Sample) -> dict[str, Any]:
    stream = taken.spec
    records = taken.records
    keys = [record_key(r, stream.primary_key) for r in records] if stream.primary_key else []
    missing_keys = sum(1 for k in keys if k is MISSING)
    cursor_missing = 0
    if stream.incremental is not None:
        cursor_missing = sum(
            1 for r in records if get_path(r, stream.incremental.cursor_field) in (MISSING, None)
        )
    totals: dict[str, int] = {}
    for p in taken.pages:
        if p.reported_total is not None:
            totals[p.total_kind] = totals.get(p.total_kind, 0) + p.reported_total
    checks = evaluate(
        stream.integrity,
        UnitStats(
            fetched=len(records),
            rejected=missing_keys + cursor_missing,
            pages=len(taken.pages),
            reported_records=totals.get("records") if not taken.more else None,
            reported_pages=totals.get("pages") if not taken.more else None,
        ),
    )
    fields = sorted({k for r in records for k in r})
    return {
        "records": len(records),
        "pages": len(taken.pages),
        "more_pages": taken.more,
        "first_key": keys[0] if keys and keys[0] is not MISSING else None,
        "last_key": keys[-1] if keys and keys[-1] is not MISSING else None,
        "fields": fields,
        "missing_primary_key": missing_keys,
        "missing_cursor": cursor_missing,
        "integrity": {c.check: c.status for c in checks},
    }


# ---------------------------------------------------------------- record / replay


def _secret_values(project: LoadedProject, env: Mapping[str, str]) -> list[str]:
    values = []
    for ref in _refs(project):
        if ref.provider == "env" and env.get(ref.name):
            values.append(env[ref.name])
    return values


def _refs(project: LoadedProject) -> list[Any]:
    texts = (
        [(project.root / "due_project.yaml").read_text(encoding="utf-8")]
        if (project.root / "due_project.yaml").exists()
        else []
    )
    for src in project.sources.values():
        if src.path.exists():
            texts.append(src.path.read_text(encoding="utf-8"))
    return [ref for text in texts for ref in find_refs(text)]


async def record(
    project: LoadedProject,
    selection: str,
    *,
    pages: int,
    env: Mapping[str, str] | None = None,
    inner: httpx.AsyncBaseTransport | None = None,
) -> tuple[Path, dict[str, Any]]:
    environment = dict(os.environ if env is None else env)
    recorder = Recorder(inner)
    at = datetime.now(UTC)
    taken = await sample(project, selection, pages, env=environment, transport=recorder, now=at)
    if taken.error is not None:
        raise taken.error
    secrets = _secret_values(project, environment)
    interactions = _redact_interactions(recorder.interactions, secrets)
    protected = _protect_pii(project, selection, interactions, environment)
    # expectations come from replaying the stored (redacted, PII-protected) cassette, so replay matches
    player = Player(interactions, secrets)
    stored = await sample(project, selection, pages, env=environment, transport=player, now=at)
    cassette = {
        "format": FORMAT,
        "selection": selection,
        "recorded_at": at.isoformat(),
        "due_version": __version__,
        "pages_cap": pages,
        "pii_protected_records": protected,
        "interactions": interactions,
        "expect": expectations(project, stored if stored.error is None else taken),
    }
    path = cassette_path(project, selection)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cassette, indent=1, ensure_ascii=False, default=str) + "\n", encoding="utf-8")
    return path, cassette


def _protect_pii(
    project: LoadedProject, selection: str, interactions: list[dict[str, Any]], env: Mapping[str, str]
) -> int:
    """Apply the stream's PII policy (explicit rules + detectors) to recorded response records, in place.

    Cassettes are committed to git, so personal data must not land there either (same rule as the lake).
    Returns how many records were passed through the policy.
    """
    from due.decode.select import select_json
    from due.preview import _resolver
    from due.run.records import stream_pii

    src_name, _, stream_name = selection.partition(".")
    stream = project.sources[src_name].streams[stream_name].spec
    salt_ref = project.project.pii.salt
    salt = _resolver(project, env).resolve(salt_ref) if salt_ref else ""
    guard = stream_pii(stream, salt, project.project.pii)
    if not guard.fields and not guard.detectors:
        return 0
    count = 0
    for item in interactions:
        res = item["response"]
        if res["encoding"] != "text":
            continue
        try:
            body = json.loads(res["body"])
        except ValueError:
            continue
        try:
            records = select_json(body, stream.records)
        # not a records page, so there are no records to protect (bandit B112)
        except Exception:  # nosec B112
            continue
        rows = records if isinstance(records, list) else [records]
        for row in rows:
            if isinstance(row, dict):
                guard.apply(row)  # mutates the record inside `body`
                count += 1
        res["body"] = json.dumps(body, ensure_ascii=False)
    return count


@dataclass
class ReplayResult:
    selection: str
    passed: bool
    differences: list[str] = field(default_factory=list)
    unexpected: list[str] = field(default_factory=list)
    expect: dict[str, Any] = field(default_factory=dict)


class Player(httpx.AsyncBaseTransport):
    """Serves recorded responses in order; an unmatched request is reported, not sent anywhere."""

    def __init__(self, interactions: list[dict[str, Any]], secrets: list[str]) -> None:
        self.pending = list(interactions)
        self.secrets = secrets
        self.unexpected: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = normalise_url(str(request.url), self.secrets)
        for i, item in enumerate(self.pending):
            if item["request"]["method"] == request.method and item["request"]["url"] == url:
                res = self.pending.pop(i)["response"]
                body = (
                    res["body"].encode("utf-8")
                    if res["encoding"] == "text"
                    else base64.b64decode(res["body"])
                )
                return httpx.Response(res["status"], headers=res["headers"], content=body, request=request)
        self.unexpected.append(f"{request.method} {url}")
        missing = int(_settings()["cassette_miss_status"])
        return httpx.Response(missing, text="not in cassette", request=request)


async def replay(project: LoadedProject, selection: str, *, path: Path | None = None) -> ReplayResult:
    file = path or cassette_path(project, selection)
    if not file.exists():
        raise ConfigError(
            [Issue(f"no cassette for {selection} at {file}; record one with `due test record {selection}`")]
        )
    cassette = json.loads(file.read_text(encoding="utf-8"))
    if cassette.get("format") != FORMAT:
        raise ConfigError([Issue(f"{file}: unsupported cassette format {cassette.get('format')}")])
    env = dict(os.environ)
    for ref in _refs(project):  # CI has no credentials: any unset `${NAME}` gets a stand-in value
        if ref.provider == "env" and not env.get(ref.name) and ref.default is None:
            env[ref.name] = REPLAY_SECRET
    secrets = _secret_values(project, env)
    player = Player(cassette["interactions"], secrets)
    at = datetime.fromisoformat(
        str(cassette["recorded_at"])
    )  # same windows and dated params as the recording
    taken = await sample(project, selection, int(cassette["pages_cap"]), env=env, transport=player, now=at)
    result = ReplayResult(selection, True, unexpected=player.unexpected, expect=cassette["expect"])
    if taken.error is not None:
        result.differences.append(f"extraction failed: {taken.error}")
    got = expectations(project, taken)
    for key, want in cassette["expect"].items():
        if got.get(key) != want:
            if key == "fields":
                added, removed = sorted(set(got[key]) - set(want)), sorted(set(want) - set(got[key]))
                result.differences.append(f"fields changed: +{added} -{removed}")
            else:
                result.differences.append(f"{key}: expected {want!r}, got {got.get(key)!r}")
    if player.unexpected:
        result.differences.append(
            f"{len(player.unexpected)} request(s) not in the cassette (the spec changed?)"
        )
    result.passed = not result.differences
    return result


def all_cassettes(project: LoadedProject) -> list[str]:
    folder = project.root / str(_settings()["cassette_dir"])
    return sorted(p.stem for p in folder.glob("*.json")) if folder.exists() else []
