"""A tiny paginated JSON API on 127.0.0.1 for the e2e tier: no network, real HTTP, real sockets.

`GET /customers?page=N` returns `{"customers": [...], "page": N, "total": T, "next": <url or null>}`.
Tests change `api.rows` between runs to create inserts, updates and deletes.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

PAGE_SIZE = 10


def customer(i: int, *, updated: str = "2026-01-01T00:00:00Z") -> dict[str, Any]:
    return {
        "id": i,
        "name": f"Customer {i}",
        "email": f"customer{i}@example.com",
        "tier": "gold" if i % 3 == 0 else "basic",
        "updated_at": updated,
    }


class FakeApi:
    def __init__(self, count: int) -> None:
        self.rows: list[dict[str, Any]] = [customer(i) for i in range(1, count + 1)]
        self.requests: list[str] = []
        api = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                api.requests.append(self.path)
                parts = urlsplit(self.path)
                if parts.path != "/customers":
                    self.send_error(404)
                    return
                page = int(parse_qs(parts.query).get("page", ["1"])[0])
                start = (page - 1) * PAGE_SIZE
                chunk = api.rows[start : start + PAGE_SIZE]
                more = start + PAGE_SIZE < len(api.rows)
                body = {
                    "customers": chunk,
                    "page": page,
                    "total": len(api.rows),
                    "next": f"{api.url}/customers?page={page + 1}" if more else None,
                }
                data = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> FakeApi:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()
