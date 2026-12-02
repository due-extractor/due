"""M9 stage 4 acceptance (ADR-012 §4): parallel `due run` processes share an API's rate limit.

Three separate processes (like three Airflow tasks on one worker) load three tables from one API that
allows 20 requests/s in total and answers 429 beyond that. With `rate_limit.scope: machine` they must
stay within the limit together (no 429); with `scope: process` each one uses the whole limit, so the
API rejects some (this is what the Airflow experiment saw: 85 rejections).

The API holds every request until all three processes have called it, so the three run truly at once.
Without that start line, a slow process start (Windows, a busy machine) let them run one after another,
under the limit even without sharing, and the `process` case saw no 429 now and then.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.e2e.test_workflows import DUE

pytestmark = pytest.mark.e2e

LIMIT = 20  # requests per second the API allows, shared by every caller (like a real API key's limit)
CONFIGURED = LIMIT  # DUE is told the exact limit: any coordination slip shows up as a 429
PAGES = 15  # per table: 3 tables x 15 = 45 requests, so ~2 s at 20/s when shared properly
OVERLOAD_PAGES = 40  # unshared, per table: long enough that the overload outlasts the API's starting bucket
TABLES = 3
START_WAIT_S = 60.0  # how long the API holds early requests for the other processes to start


class LimitedApi:
    def __init__(self, pages: int) -> None:
        self.tokens, self.at, self.lock = float(LIMIT), time.monotonic(), threading.Lock()
        self.requests = self.throttled = 0
        self.callers: set[str] = set()
        self.all_started = threading.Event()
        api = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                with api.lock:
                    api.callers.add(urlsplit(self.path).path)  # one table, so one process, per path
                    if len(api.callers) == TABLES:
                        api.all_started.set()
                api.all_started.wait(START_WAIT_S)  # the start line: nobody is served before all have called
                with api.lock:
                    api.requests += 1
                    now = time.monotonic()
                    api.tokens = min(LIMIT, api.tokens + (now - api.at) * LIMIT)
                    api.at = now
                    allowed = api.tokens >= 1
                    if allowed:
                        api.tokens -= 1
                    else:
                        api.throttled += 1
                if not allowed:
                    self._send(429, {"error": "rate limited"}, {"Retry-After": "1"})
                    return
                page = int(parse_qs(urlsplit(self.path).query).get("page", ["1"])[0])
                rows = [{"id": page * 10 + i} for i in range(10)] if page <= pages else []
                self._send(200, rows, {})

            def _send(self, status: int, body: Any, headers: dict[str, str]) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def project(root: Path, url: str, scope: str) -> Path:
    (root / "sources").mkdir(parents=True)
    (root / "due_project.yaml").write_text(
        "spec_version: 1\nname: shared\ndestination: { url: 'file://./lake' }\npii: { detect: [] }\n",
        encoding="utf-8",
    )
    streams = "".join(
        f'  t{i}:\n    request: {{ path: /t{i}, params: {{ page: 1 }} }}\n    records: "$"\n'
        "    primary_key: id\n    paginate: { type: page_number, size: 10 }\n"
        for i in range(1, TABLES + 1)
    )
    (root / "sources" / "api.yaml").write_text(
        f"spec_version: 1\nsource:\n  name: api\n  base_url: {url}\n"
        f"  rate_limit: {{ requests_per_second: {CONFIGURED}, burst: 5, scope: {scope} }}\n"
        f"streams:\n{streams}",
        encoding="utf-8",
    )
    return root


@pytest.mark.parametrize("scope", ["machine", "process"])
def test_parallel_processes_share_the_api_limit(tmp_path: Path, scope: str) -> None:
    assert DUE
    pages = PAGES if scope == "machine" else OVERLOAD_PAGES
    api = LimitedApi(pages)
    try:
        root = project(tmp_path / scope, api.url, scope)
        env = {**os.environ, "PYTHONIOENCODING": "utf-8", "DUE_STATE_DIR": str(tmp_path / "state")}
        procs = [
            subprocess.Popen([DUE, "run", f"api.t{i}", "-C", str(root)], env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
            for i in range(1, TABLES + 1)
        ]  # fmt: skip
        outputs = [p.communicate(timeout=120) for p in procs]
        assert all(p.returncode == 0 for p in procs), outputs  # all three tables committed
    finally:
        api.close()
    print(f"scope={scope}: {api.requests} requests, {api.throttled} rejected (429)")
    if scope == "machine":
        assert api.throttled == 0, f"{api.throttled} of {api.requests} rejected; outputs: {outputs}"
        assert api.requests == TABLES * (pages + 1)
    else:  # each process thinks it has the whole limit: together they exceed it
        assert api.all_started.is_set()
        assert api.throttled > 0, "expected rejections without a shared limit"
