"""`due init`: draft a source spec from a URL, a curl command, a HAR file, a Postman collection or an
OpenAPI document (plan §4.8).

Secrets are never written: an Authorization header, API key or password found in the input becomes
a `${NAME}` placeholder plus a `params:` hint, and the real value is only used in memory for the
optional probe request. The result is a commented YAML file that `due validate` accepts; it is a
starting point to review, not a finished connector.
"""

from __future__ import annotations

import base64
import json
import math
import re
import shlex
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx
import yaml

from due import __version__
from due._brand import BYLINE, PRODUCT
from due.devx.analyze import (
    field_stats,
    find_records,
    safe_name,
    suggest_cursor,
    suggest_pagination,
    suggest_pii,
    suggest_primary_key,
)
from due.errors import ConfigError, Issue
from due.spec.loader import builtin_defaults
from due.units import parse_duration


def _settings() -> dict[str, Any]:
    devx: dict[str, Any] = builtin_defaults()["internal"]["devx"]
    return devx


# ---------------------------------------------------------------- the draft


@dataclass
class StreamDraft:
    name: str
    path: str
    method: str = "GET"
    params: dict[str, Any] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    body: Any = None
    records: str | None = None
    paginate: dict[str, Any] | None = None
    paginate_reason: str = ""
    primary_key: str | None = None
    cursor: tuple[str, str] | None = None
    pii: dict[str, str] = field(default_factory=dict)
    sampled: int | None = None
    notes: list[str] = field(default_factory=list)


@dataclass
class SourceDraft:
    name: str
    base_url: str
    origin: str
    auth: dict[str, Any] | None = None
    headers: dict[str, str] = field(default_factory=dict)
    streams: list[StreamDraft] = field(default_factory=list)
    secrets: dict[str, str] = field(default_factory=dict)
    """Placeholder name → what it holds (becomes `params:` hints)."""
    probe_secrets: dict[str, str] = field(default_factory=dict)
    """Placeholder name → the real value, kept in memory only for the probe request."""
    notes: list[str] = field(default_factory=list)

    def placeholder(self, suffix: str, description: str, value: str | None = None) -> str:
        name = f"{self.name.upper()}_{suffix}"
        self.secrets[name] = description
        if value:
            self.probe_secrets[name] = value
        return "${" + name + "}"


def _flow(value: Any) -> str:
    text = yaml.safe_dump(value, default_flow_style=True, sort_keys=False, width=math.inf, allow_unicode=True)
    return text.strip().removesuffix("...").strip()


def render(draft: SourceDraft) -> str:
    """Commented YAML for the draft."""
    today = datetime.now(UTC).date().isoformat()
    lines = [
        f"# Drafted by `due init {draft.origin}` on {today} · {PRODUCT} {__version__} · {BYLINE}",
        "# Review before running: due validate · due preview <source.stream> · due doctor · due discover",
    ]
    lines += [f"# note: {n}" for n in draft.notes]
    lines += ["spec_version: 1", "source:", f"  name: {draft.name}", f"  base_url: {_flow(draft.base_url)}"]
    if draft.headers:
        lines.append(f"  headers: {_flow(draft.headers)}")
    if draft.auth:
        lines.append(f"  auth: {_flow(draft.auth)}")
    if draft.secrets:
        names = ", ".join(sorted(draft.secrets))
        lines.append(f"  # set {names} in your environment or a .env file next to due_project.yaml")
    lines.append("streams:")
    for s in draft.streams:
        lines.append(f"  {s.name}:")
        for note in s.notes:
            lines.append(f"    # note: {note}")
        request: dict[str, Any] = {}
        if s.method != "GET":
            request["method"] = s.method
        request["path"] = s.path
        if s.params:
            request["params"] = s.params
        if s.headers:
            request["headers"] = s.headers
        if s.body is not None:
            request["json"] = s.body
        lines.append(f"    request: {_flow(request)}")
        if s.records:
            lines.append(f"    records: {_flow(s.records)}")
        if s.paginate:
            lines.append(f"    paginate: {_flow(s.paginate)}   # {s.paginate_reason}")
        elif s.paginate_reason:
            lines.append(f"    # paginate: none · {s.paginate_reason}")
        if s.primary_key:
            lines.append(f"    primary_key: {s.primary_key}")
        else:
            lines.append("    # primary_key: <field>   # no unique id found in the sample; needed for dedup")
        lines.append("    full_refresh: { grain: day }")
        if s.cursor:
            path, kind = s.cursor
            suggestion = {
                "cursor_field": path,
                "cursor_type": kind,
                "param": "<since-parameter>",
                "start": today,
            }
            lines.append(
                "    # for incremental loads, replace full_refresh with this (and set the 'since' param):"
            )
            lines.append(f"    # incremental: {_flow(suggestion)}")
        if s.pii:
            rules = dict.fromkeys(s.pii, "hash")
            found = ", ".join(f"{k} ({v})" for k, v in s.pii.items())
            lines.append(f"    # PII seen in the sample: {found}. Decide explicitly, e.g.:")
            lines.append(f"    # pii: {{ fields: {_flow(rules)} }}")
        if s.sampled is not None:
            lines.append(f"    # sampled {s.sampled} record(s) while drafting")
    if draft.secrets:
        lines.append("")
        lines.append(
            "# Declare the placeholders in due_project.yaml so `due validate --check-secrets` can check them:"
        )
        lines.append("# params:")
        for name, description in sorted(draft.secrets.items()):
            lines.append(f"#   {name}: {{ description: {_flow(description)}, secret: true }}")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- shared helpers


def _split_url(url: str) -> tuple[str, str, dict[str, Any]]:
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        raise ConfigError([Issue(f"not an absolute URL: {url!r}")])
    params: dict[str, Any] = {}
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        params[key] = (
            int(value) if value.isdigit() and len(value) <= int(_settings()["int_param_digits"]) else value
        )  # due: allow-literal (int-ish params)
    return f"{parts.scheme}://{parts.netloc}", parts.path or "/", params


def _host_name(host: str) -> str:
    """api.github.com → github, www.dummyjson.com → dummyjson, rickandmortyapi.com → rickandmortyapi."""
    labels = [x for x in host.split(":")[0].lower().split(".") if x]
    while len(labels) > 2 and labels[0] in ("www", "api", "apis", "rest", "data", "m"):  # due: allow-literal
        labels = labels[1:]
    if len(labels) == 2 and labels[0] in ("www", "api"):  # due: allow-literal
        labels = labels[1:]
    return safe_name(labels[0] if labels else "api", "api")


def _stream_name(path: str, method: str = "GET", taken: set[str] | None = None) -> str:
    segments = [seg for seg in path.split("/") if seg and not re.fullmatch(r"\{.*\}|\d+|v\d+|api", seg)]
    base = safe_name(segments[-1] if segments else "items", "stream")
    if method not in ("GET",):
        base = safe_name(f"{method.lower()}_{base}", "stream")
    name, n = base, len([base]) + 1  # the second stream with a name becomes <name>_2
    while taken is not None and name in taken:
        name, n = f"{base}_{n}", n + 1
    if taken is not None:
        taken.add(name)
    return name


def _secret_header(draft: SourceDraft, name: str, value: str) -> bool:
    """Turn a credential header into source auth with a placeholder. True when it was a secret."""
    lowered = name.lower()
    if lowered not in _settings()["secret_headers"]:
        return False
    if lowered == "authorization":
        scheme, _, credential = value.partition(" ")
        if scheme.lower() == "bearer":
            draft.auth = {
                "type": "bearer",
                "token": draft.placeholder("TOKEN", "bearer token", credential.strip()),
            }
        elif scheme.lower() == "basic":
            try:
                user, _, password = base64.b64decode(credential.strip()).decode("utf-8").partition(":")
            except ValueError:
                user, password = "<user>", ""
            draft.auth = {
                "type": "basic",
                "username": user,
                "password": draft.placeholder("PASSWORD", f"password for {user}", password),
            }
        else:
            draft.auth = {
                "type": "api_key",
                "in": "header",
                "name": name,
                "value": draft.placeholder("AUTH", f"{name} header value", value),
            }
        return True
    if lowered == "cookie":
        draft.notes.append("a Cookie header was dropped: session cookies expire; use an API token instead")
        return True
    draft.auth = {
        "type": "api_key",
        "in": "header",
        "name": name,
        "value": draft.placeholder("API_KEY", f"{name} header value", value),
    }
    return True


def _secret_params(draft: SourceDraft, params: dict[str, Any]) -> dict[str, Any]:
    kept = {}
    for key, value in params.items():
        if key.lower() in _settings()["secret_params"] and draft.auth is None:
            draft.auth = {
                "type": "api_key",
                "in": "query",
                "name": key,
                "value": draft.placeholder("API_KEY", f"'{key}' query parameter", str(value)),
            }
        elif key.lower() in _settings()["secret_params"]:
            continue
        else:
            kept[key] = value
    return kept


_SKIP_HEADERS = {
    "accept-encoding",
    "content-length",
    "host",
    "connection",
    "user-agent",
    "origin",
    "referer",
    "sec-fetch-mode",
    "sec-fetch-site",
    "sec-fetch-dest",
    "sec-ch-ua",
    "sec-ch-ua-mobile",
    "sec-ch-ua-platform",
    "accept-language",
    "cache-control",
    "pragma",
    "priority",
    "dnt",
}


def _plain_headers(draft: SourceDraft, headers: Mapping[str, str]) -> dict[str, str]:
    kept: dict[str, str] = {}
    for name, value in headers.items():
        if _secret_header(draft, name, value) or name.lower() in _SKIP_HEADERS or name.startswith(":"):
            continue
        if name.lower() in ("accept", "content-type") and "json" in value:
            continue  # DUE sends JSON requests and accepts any response type
        kept[name] = value
    return kept


def analyse(stream: StreamDraft, body: Any, headers: Mapping[str, str], detectors: tuple[str, ...]) -> None:
    """Fill records / pagination / key / cursor / PII suggestions from one response body."""
    selector, records = find_records(body)
    stream.records = selector
    stream.sampled = len(records)
    hint = suggest_pagination(body, headers, stream.params, len(records))
    stream.paginate, stream.paginate_reason = hint.paginate, hint.reason
    stats = field_stats(records)
    stream.primary_key = suggest_primary_key(stats)
    stream.cursor = suggest_cursor(stats)
    stream.pii = suggest_pii(stats, detectors)


def _probe(
    draft: SourceDraft, stream: StreamDraft, detectors: tuple[str, ...], transport: httpx.BaseTransport | None
) -> None:
    """One live request with the real credentials (memory only), then analyse the answer."""
    url = draft.base_url + stream.path
    headers = {**draft.headers, **stream.headers}
    params = dict(stream.params)
    auth = draft.auth or {}
    real = {f"${{{k}}}": v for k, v in draft.probe_secrets.items()}
    if auth.get("type") == "bearer":
        headers["Authorization"] = f"Bearer {real.get(auth['token'], '')}"
    elif auth.get("type") == "basic":
        token = base64.b64encode(f"{auth['username']}:{real.get(auth['password'], '')}".encode()).decode()
        headers["Authorization"] = f"Basic {token}"
    elif auth.get("type") == "api_key" and auth.get("in") == "header":
        headers[auth["name"]] = real.get(auth["value"], "")
    elif auth.get("type") == "api_key":
        params[auth["name"]] = real.get(auth["value"], "")
    timeout = parse_duration(str(builtin_defaults()["internal"]["observe"]["send_timeout"])).total_seconds()
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True, transport=transport) as client:
            response = client.request(
                stream.method,
                url,
                params=params,
                headers=headers,
                json=stream.body if stream.body is not None else None,
            )
    except httpx.HTTPError as exc:
        stream.notes.append(f"probe request failed ({type(exc).__name__}); fill records/pagination by hand")
        return
    if response.status_code in (httpx.codes.UNAUTHORIZED, httpx.codes.FORBIDDEN):
        stream.notes.append(f"the API answered HTTP {response.status_code}: it needs credentials (add auth)")
        return
    if response.status_code >= httpx.codes.BAD_REQUEST:
        stream.notes.append(f"the API answered HTTP {response.status_code} while drafting")
        return
    try:
        body = response.json()
    except ValueError:
        stream.notes.append(
            f"the response is not JSON ({response.headers.get('content-type', '?')}); set decode:"
        )
        return
    analyse(stream, body, response.headers, detectors)


# ---------------------------------------------------------------- inputs


def from_url(
    url: str,
    *,
    name: str | None = None,
    probe: bool = True,
    detectors: tuple[str, ...] = (),
    transport: httpx.BaseTransport | None = None,
) -> SourceDraft:
    base, path, params = _split_url(url)
    draft = SourceDraft(name or _host_name(urlsplit(url).hostname or "api"), base, "--from-url")
    stream = StreamDraft(_stream_name(path), path, params=_secret_params(draft, params))
    draft.streams.append(stream)
    if probe:
        _probe(draft, stream, detectors, transport)
    return draft


def parse_curl(command: str) -> tuple[str, str, dict[str, str], Any, tuple[str, str] | None]:
    """(method, url, headers, json body, basic user:pass) from a `curl …` command (bash quoting)."""
    text = re.sub(r"\\\r?\n", " ", command.strip())  # line continuations
    words = shlex.split(text)
    if words and words[0].lower() in ("curl", "curl.exe"):
        words = words[1:]
    method, url, headers, data, user, force_get = "", "", {}, None, None, False
    takes_value = {
        "-X",
        "--request",
        "-H",
        "--header",
        "-d",
        "--data",
        "--data-raw",
        "--data-binary",
        "--data-ascii",
        "--data-urlencode",
        "-u",
        "--user",
        "--url",
        "-A",
        "--user-agent",
        "-b",
        "--cookie",
        "-e",
        "--referer",
        "-o",
        "--output",
        "-m",
        "--max-time",
        "--connect-timeout",
    }
    i = 0
    while i < len(words):
        word = words[i]
        value = words[i + 1] if word in takes_value and i + 1 < len(words) else None
        if word in ("-X", "--request"):
            method = str(value).upper()
        elif word in ("-H", "--header"):
            key, _, val = str(value).partition(":")
            headers[key.strip()] = val.strip()
        elif word.startswith("--data") or word == "-d":
            data = value
        elif word in ("-u", "--user"):
            u, _, p = str(value).partition(":")
            user = (u, p)
        elif word in ("-b", "--cookie"):
            headers["Cookie"] = str(value)
        elif word == "--url":
            url = str(value)
        elif word in ("-G", "--get"):
            force_get = True
        elif not word.startswith("-") and not url:
            url = word
        i += 1 + (value is not None)  # a flag, or a flag and its value
    if not url:
        raise ConfigError([Issue("no URL found in the curl command")])
    body: Any = None
    if data is not None and not force_get:
        try:
            body = json.loads(data)
        except ValueError:
            body = None
            if data:
                headers.setdefault("X-Due-Form-Body", "dropped")
    method = method or ("POST" if body is not None else "GET")
    return method, url, headers, body, user


def from_curl(
    command: str,
    *,
    name: str | None = None,
    probe: bool = True,
    detectors: tuple[str, ...] = (),
    transport: httpx.BaseTransport | None = None,
) -> SourceDraft:
    method, url, headers, body, user = parse_curl(command)
    base, path, params = _split_url(url)
    draft = SourceDraft(name or _host_name(urlsplit(url).hostname or "api"), base, "--from-curl")
    if user:
        draft.auth = {
            "type": "basic",
            "username": user[0],
            "password": draft.placeholder("PASSWORD", f"password for {user[0]}", user[1]),
        }
    form = headers.pop("X-Due-Form-Body", None)
    if form:
        draft.notes.append("a non-JSON request body was dropped; DUE sends JSON bodies (request.json)")
    draft.headers = _plain_headers(draft, headers)
    stream = StreamDraft(
        _stream_name(path, method), path, method=method, params=_secret_params(draft, params), body=body
    )
    draft.streams.append(stream)
    if probe:
        _probe(draft, stream, detectors, transport)
    return draft


def from_har(path: Path, *, name: str | None = None, detectors: tuple[str, ...] = ()) -> SourceDraft:
    """API calls recorded by a browser (DevTools → Save all as HAR). Uses the recorded responses only."""
    har = json.loads(path.read_text(encoding="utf-8"))
    entries = [e for e in har.get("log", {}).get("entries", []) if _is_api_entry(e)]
    if not entries:
        raise ConfigError(
            [Issue(f"{path}: no JSON API calls (2xx, GET/POST, JSON response) in this HAR file")]
        )
    hosts = Counter(urlsplit(e["request"]["url"]).netloc for e in entries)
    host, _ = hosts.most_common(1)[0]
    first = next(e for e in entries if urlsplit(e["request"]["url"]).netloc == host)
    base = f"{urlsplit(first['request']['url']).scheme}://{host}"
    draft = SourceDraft(name or _host_name(host), base, f"--from-har {path.name}")
    if len(hosts) > 1:
        others = ", ".join(h for h in hosts if h != host)
        draft.notes.append(
            f"calls to other hosts were skipped ({others}); run init again with --name for them"
        )
    taken: set[str] = set()
    seen: set[tuple[str, str]] = set()
    for entry in entries:
        req = entry["request"]
        parts = urlsplit(req["url"])
        if parts.netloc != host or (req["method"], parts.path) in seen:
            continue
        seen.add((req["method"], parts.path))
        if len(draft.streams) >= int(_settings()["init_streams_max"]):
            draft.notes.append("stream limit reached; more calls were recorded than were drafted")
            break
        _, spath, params = _split_url(req["url"])
        headers = {h["name"]: h["value"] for h in req.get("headers", [])}
        plain = _plain_headers(draft, headers)
        if plain and not draft.headers:
            draft.headers = plain
        body: Any = None
        if req.get("postData", {}).get("text"):
            try:
                body = json.loads(req["postData"]["text"])
            except ValueError:
                body = None
        stream = StreamDraft(
            _stream_name(spath, req["method"], taken),
            spath,
            method=req["method"],
            params=_secret_params(draft, params),
            body=body,
        )
        content = entry["response"].get("content", {})
        text = content.get("text") or ""
        if content.get("encoding") == "base64":
            text = base64.b64decode(text).decode("utf-8", errors="replace")
        try:
            analyse(
                stream,
                json.loads(text),
                {h["name"]: h["value"] for h in entry["response"].get("headers", [])},
                detectors,
            )
        except ValueError:
            stream.notes.append(
                "the recorded response body was not saved in the HAR; run `due discover` later"
            )
        draft.streams.append(stream)
    return draft


def _is_api_entry(entry: Mapping[str, Any]) -> bool:
    try:
        req, res = entry["request"], entry["response"]
        mime = str(res.get("content", {}).get("mimeType", ""))
        return (
            req["method"] in ("GET", "POST") and httpx.codes.is_success(int(res["status"])) and "json" in mime
        )  # due: allow-literal (HTTP 2xx)
    except (KeyError, TypeError, ValueError):
        return False


_POSTMAN_VAR = re.compile(r"\{\{\s*([A-Za-z0-9_.-]+)\s*\}\}")


def from_postman(path: Path, *, name: str | None = None) -> SourceDraft:
    """A Postman collection (v2.0/v2.1 export). Variables become `${…}` placeholders; nothing is called."""
    collection = json.loads(path.read_text(encoding="utf-8"))
    info = collection.get("info", {})
    variables = {v.get("key"): v.get("value") for v in collection.get("variable", []) if isinstance(v, dict)}
    requests: list[tuple[str, dict[str, Any]]] = []

    def walk(items: list[Any], prefix: str) -> None:
        for item in items:
            if "item" in item:
                walk(item["item"], f"{prefix}{item.get('name', '')}/")
            elif "request" in item:
                requests.append((f"{prefix}{item.get('name', '')}", item["request"]))

    walk(collection.get("item", []), "")
    if not requests:
        raise ConfigError([Issue(f"{path}: no requests in this Postman collection")])
    src_name = name or safe_name(str(info.get("name") or path.stem), "api")
    draft = SourceDraft(src_name, "", f"--from-postman {path.name}")

    def resolve(text: str) -> str:
        def sub(m: re.Match[str]) -> str:
            key = m.group(1)
            value = variables.get(key)
            secretish = any(s in key.lower() for s in ("token", "key", "secret", "password", "auth"))
            if value and not secretish:
                return str(value)
            placeholder = draft.placeholder(
                safe_name(key, "var").upper(), f"Postman variable {key}", str(value or "")
            )
            return placeholder

        return _POSTMAN_VAR.sub(sub, text)

    hosts: Counter[str] = Counter()
    resolved = []
    for label, req in requests:
        if isinstance(req, str):
            req = {"url": req, "method": "GET"}
        url = req.get("url")
        raw = url.get("raw") if isinstance(url, dict) else url
        full = resolve(str(raw or ""))
        if not full.startswith("http"):
            full = "https://" + full.lstrip("/")
        parts = urlsplit(full)
        hosts[f"{parts.scheme}://{parts.netloc}"] += 1
        resolved.append((label, req, full))
    draft.base_url = hosts.most_common(1)[0][0]
    auth = collection.get("auth")
    if isinstance(auth, dict):
        _postman_auth(draft, auth, resolve)
    taken: set[str] = set()
    for label, req, full in resolved:
        if not full.startswith(draft.base_url):
            draft.notes.append(f"'{label}' targets another host and was skipped")
            continue
        if len(draft.streams) >= int(_settings()["init_streams_max"]):
            draft.notes.append("stream limit reached; more requests exist than were drafted")
            break
        if isinstance(req.get("auth"), dict) and draft.auth is None:
            _postman_auth(draft, req["auth"], resolve)
        _, spath, params = _split_url(full)
        headers = {
            h["key"]: resolve(str(h.get("value", ""))) for h in req.get("header", []) if not h.get("disabled")
        }
        body: Any = None
        raw_body = (req.get("body") or {}).get("raw")
        if raw_body:
            try:
                body = json.loads(resolve(raw_body))
            except ValueError:
                body = None
        method = str(req.get("method", "GET")).upper()
        stream = StreamDraft(
            _stream_name(spath, method, taken),
            spath,
            method=method,
            params=_secret_params(draft, params),
            headers=_plain_headers(draft, headers),
            body=body,
        )
        stream.notes.append(f"from Postman request '{label}'; run `due discover` to fill records and keys")
        draft.streams.append(stream)
    return draft


def _postman_auth(draft: SourceDraft, auth: Mapping[str, Any], resolve: Any) -> None:
    kind = auth.get("type")
    values = {i.get("key"): i.get("value") for i in auth.get(kind, []) if isinstance(i, dict)} if kind else {}
    if kind == "bearer":
        draft.auth = {
            "type": "bearer",
            "token": _placeholder_for(draft, "TOKEN", "bearer token", values.get("token"), resolve),
        }
    elif kind == "basic":
        draft.auth = {
            "type": "basic",
            "username": str(values.get("username", "")),
            "password": _placeholder_for(draft, "PASSWORD", "password", values.get("password"), resolve),
        }
    elif kind == "apikey":
        where = "query" if values.get("in") == "query" else "header"
        draft.auth = {
            "type": "api_key",
            "in": where,
            "name": str(values.get("key", "X-API-Key")),
            "value": _placeholder_for(draft, "API_KEY", "API key", values.get("value"), resolve),
        }


def _placeholder_for(draft: SourceDraft, suffix: str, description: str, value: Any, resolve: Any) -> str:
    text = str(value or "")
    if _POSTMAN_VAR.fullmatch(text.strip()):
        return str(resolve(text))  # already a variable → a placeholder of its own name
    return draft.placeholder(suffix, description, text)


def from_openapi(
    location: str, *, name: str | None = None, transport: httpx.BaseTransport | None = None
) -> SourceDraft:
    """OpenAPI 3 / Swagger 2 (JSON or YAML, file or URL): one stream per list-returning GET without
    required path parameters. Nothing else is called."""
    if location.startswith(("http://", "https://")):
        timeout = parse_duration(
            str(builtin_defaults()["internal"]["observe"]["send_timeout"])
        ).total_seconds()
        with httpx.Client(timeout=timeout, follow_redirects=True, transport=transport) as client:
            response = client.get(location)
            response.raise_for_status()
            text = response.text
    else:
        text = Path(location).read_text(encoding="utf-8")
    doc = yaml.safe_load(text)
    if not isinstance(doc, dict) or not ("openapi" in doc or "swagger" in doc):
        raise ConfigError([Issue(f"{location}: not an OpenAPI or Swagger document")])
    title = str(doc.get("info", {}).get("title") or "api")
    if "openapi" in doc:
        servers = doc.get("servers") or [{"url": "/"}]
        base = str(servers[0].get("url", "/"))
        if base.startswith("/") and location.startswith("http"):
            parts = urlsplit(location)
            base = f"{parts.scheme}://{parts.netloc}{base}"
    else:
        scheme = (doc.get("schemes") or ["https"])[0]
        base = f"{scheme}://{doc.get('host', 'localhost')}{doc.get('basePath', '')}"
    draft = SourceDraft(
        name or safe_name(title, "api"),
        base.rstrip("/"),
        f"--from-openapi {Path(location).name if not location.startswith('http') else location}",
    )
    _openapi_auth(draft, doc)
    taken: set[str] = set()
    skipped = 0
    for path, item in (doc.get("paths") or {}).items():
        op = (item or {}).get("get")
        if not isinstance(op, dict):
            continue
        params = [_deref(doc, p) for p in (item.get("parameters") or []) + (op.get("parameters") or [])]
        if any(p.get("in") == "path" for p in params):
            skipped += 1
            continue
        schema = _response_schema(doc, op)
        selector, item_schema = _list_items(doc, schema)
        if item_schema is None:
            continue
        if len(draft.streams) >= int(_settings()["init_streams_max"]):
            draft.notes.append("stream limit reached; more list endpoints exist than were drafted")
            break
        stream = StreamDraft(
            _stream_name(str(op.get("operationId") or path), "GET", taken), path, records=selector
        )
        props = (item_schema or {}).get("properties") or {}
        stream.primary_key = next((k for k in _settings()["key_names"] if k in props), None)
        stream.cursor = _openapi_cursor(props)
        stream.paginate, stream.paginate_reason = _openapi_paging(params)
        if op.get("summary"):
            stream.notes.append(str(op["summary"])[: int(_settings()["init_note_chars"])])
        draft.streams.append(stream)
    if skipped:
        draft.notes.append(
            f"{skipped} GET endpoint(s) with path parameters were skipped (child streams; see SPEC parent:)"
        )
    if not draft.streams:
        raise ConfigError([Issue(f"{location}: no list-returning GET endpoints without path parameters")])
    return draft


def _deref(doc: Mapping[str, Any], node: Any) -> Any:
    seen = 0
    while isinstance(node, dict) and "$ref" in node and seen < len(doc):
        ref = str(node["$ref"]).lstrip("#/").split("/")
        target: Any = doc
        for part in ref:
            target = (
                target.get(part.replace("~1", "/").replace("~0", "~"), {}) if isinstance(target, dict) else {}
            )
        node, seen = target, seen + 1
    return node


def _response_schema(doc: Mapping[str, Any], op: Mapping[str, Any]) -> Any:
    responses = op.get("responses") or {}
    ok = _deref(
        doc,
        responses.get(str(httpx.codes.OK))
        or responses.get(int(httpx.codes.OK))
        or responses.get("default")
        or {},
    )
    if "content" in ok:
        media: Any = ok["content"].get("application/json") or next(iter(ok["content"].values()), {})
        return _deref(doc, media.get("schema") or {})
    return _deref(doc, ok.get("schema") or {})


def _list_items(doc: Mapping[str, Any], schema: Any) -> tuple[str, Any]:
    schema = _deref(doc, schema)
    if not isinstance(schema, dict):
        return "$", None
    if schema.get("type") == "array" or "items" in schema:
        return "$", _deref(doc, schema.get("items") or {})
    for key, prop in (schema.get("properties") or {}).items():
        prop = _deref(doc, prop)
        if isinstance(prop, dict) and (prop.get("type") == "array" or "items" in prop):
            return str(key), _deref(doc, prop.get("items") or {})
    return "$", None


def _openapi_cursor(props: Mapping[str, Any]) -> tuple[str, str] | None:
    preferred = [str(n) for n in _settings()["cursor_names"]]
    found = []
    for key, prop in props.items():
        if isinstance(prop, dict) and prop.get("format") in ("date-time", "date"):
            score = next((i for i, n in enumerate(preferred) if n in key.lower()), len(preferred))
            found.append((score, key, "date" if prop.get("format") == "date" else "iso8601"))
    if not found:
        return None
    best = min(found)
    score, key, kind = best
    return (key, kind) if score < len(preferred) else None


def _openapi_paging(params: list[Any]) -> tuple[dict[str, Any] | None, str]:
    names = {str(p.get("name", "")).lower(): str(p.get("name")) for p in params if p.get("in") == "query"}
    s = _settings()
    size = next((names[n] for n in s["size_params"] if n in names), None)
    for n in s["page_params"]:
        if n in names:
            spec: dict[str, Any] = {"type": "page_number", "param": names[n], "start": 1}
            if size:
                spec.update(
                    size_param=size, size=int(_settings()["init_page_size"])
                )  # due: allow-literal (a typical page size to start from)
            return spec, f"the operation takes a '{names[n]}' page parameter"
    for n in s["offset_params"]:
        if n in names:
            return (
                {
                    "type": "offset_limit",
                    "offset_param": names[n],
                    "limit_param": size or "limit",
                    "limit": int(_settings()["init_page_size"]),
                },  # due: allow-literal
                f"the operation takes a '{names[n]}' offset parameter",
            )
    for n in ("cursor", "after", "page_token", "pagetoken", "next", "continuation"):
        if n in names:
            return (
                {"type": "cursor", "cursor_path": "<path-to-next-cursor>", "param": names[n]},
                f"the operation takes a '{names[n]}' cursor parameter; set cursor_path from a real response",
            )
    return None, "no pagination parameters in the operation"


def _openapi_auth(draft: SourceDraft, doc: Mapping[str, Any]) -> None:
    schemes = (doc.get("components") or {}).get("securitySchemes") or doc.get("securityDefinitions") or {}
    for scheme in schemes.values():
        scheme = _deref(doc, scheme)
        kind = scheme.get("type")
        if kind == "apiKey" and scheme.get("in") in ("header", "query"):
            draft.auth = {
                "type": "api_key",
                "in": scheme["in"],
                "name": scheme.get("name", "X-API-Key"),
                "value": draft.placeholder("API_KEY", f"API key ({scheme.get('name')})"),
            }
            return
        if kind == "http" and scheme.get("scheme", "").lower() == "bearer":
            draft.auth = {"type": "bearer", "token": draft.placeholder("TOKEN", "bearer token")}
            return
        if kind in ("http", "basic") and scheme.get("scheme", "basic").lower() == "basic":
            draft.auth = {
                "type": "basic",
                "username": f"${{{draft.name.upper()}_USER}}",
                "password": draft.placeholder("PASSWORD", "password"),
            }
            draft.secrets[f"{draft.name.upper()}_USER"] = "user name"
            return
        if kind == "oauth2":
            flows = scheme.get("flows") or {}
            cc = flows.get("clientCredentials") or (
                {"tokenUrl": scheme.get("tokenUrl")} if scheme.get("flow") == "application" else None
            )
            if cc:
                draft.auth = {
                    "type": "oauth2_client_credentials",
                    "token_url": cc.get("tokenUrl", ""),
                    "client_id": f"${{{draft.name.upper()}_CLIENT_ID}}",
                    "client_secret": draft.placeholder("CLIENT_SECRET", "OAuth2 client secret"),
                    "scopes": sorted((cc.get("scopes") or {}).keys()),
                }
                draft.secrets[f"{draft.name.upper()}_CLIENT_ID"] = "OAuth2 client id"
                return
    if schemes:
        draft.notes.append(
            "the API declares an auth scheme DUE can't map automatically; set source.auth by hand"
        )


# ---------------------------------------------------------------- writing


PROJECT_TEMPLATE = """\
# DUE project · {byline}
# Drafted by `due init` on {today}. Every setting has a default in DUE's defaults.yaml;
# `due config show` prints the effective value and where it came from.
spec_version: 1
name: {name}
sources: "sources/*.yaml"

profiles:
  dev:
    destination: {{ url: "file://./lake", format: ndjson, compression: gzip }}
  # prod:
  #   destination: {{ url: "s3://my-bucket/raw", format: parquet, compression: zstd }}  # due-extractor[s3]

pii:
  detect: [email, phone, card, token]   # protect PII-looking values before anything is written
  default_action: hash
  salt: "${{DUE_PII_SALT:-change-me-in-real-projects}}"

# alerts:
#   channels:
#     team: {{ type: slack, webhook: "${{SLACK_WEBHOOK}}" }}
#   rules:
#     - {{ on: [run.failed, integrity.failed], channels: [team] }}

observe: {{ log_format: pretty, report: true }}
"""


def write_draft(draft: SourceDraft, project_dir: Path, *, force: bool = False) -> tuple[Path, bool]:
    """Write sources/<name>.yaml (and a commented project file when none exists). (path, project_created)."""
    project_dir.mkdir(parents=True, exist_ok=True)
    created = False
    project_file = project_dir / "due_project.yaml"
    if not project_file.exists():
        project_file.write_text(
            PROJECT_TEMPLATE.format(
                byline=BYLINE,
                today=datetime.now(UTC).date().isoformat(),
                name=safe_name(project_dir.resolve().name, "project").replace("_", "-"),
            ),
            encoding="utf-8",
        )
        created = True
    target = project_dir / "sources" / f"{draft.name}.yaml"
    if target.exists() and not force:
        raise ConfigError([Issue(f"{target} already exists; use --force to overwrite or --name for another")])
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render(draft), encoding="utf-8")
    return target, created


def write_project(project_dir: Path) -> Path:
    project_dir.mkdir(parents=True, exist_ok=True)
    project_file = project_dir / "due_project.yaml"
    if project_file.exists():
        raise ConfigError([Issue(f"{project_file} already exists")])
    project_file.write_text(
        PROJECT_TEMPLATE.format(
            byline=BYLINE,
            today=datetime.now(UTC).date().isoformat(),
            name=safe_name(project_dir.resolve().name, "project").replace("_", "-"),
        ),
        encoding="utf-8",
    )
    (project_dir / "sources").mkdir(exist_ok=True)
    return project_file
