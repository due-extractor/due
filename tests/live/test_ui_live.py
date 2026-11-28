"""`due ui` against a real public API: wizard probe → preview → doctor → save & run → live events.
Run with: pytest -m live"""

from __future__ import annotations

import json
import time
import warnings
from pathlib import Path

import pytest

from due.ui.app import create_app

with warnings.catch_warnings():  # Starlette 1.x nudges towards httpx2 for its test client
    warnings.simplefilter("ignore")
    from starlette.testclient import TestClient

pytestmark = pytest.mark.live
BASE = "http://127.0.0.1:8765"
HX = {"origin": BASE, "hx-request": "true"}


def test_ui_wizard_builds_and_runs_a_real_source(tmp_path: Path) -> None:
    c = TestClient(create_app(tmp_path, token="t", port=8765), base_url=BASE, follow_redirects=False)
    assert c.get("/?token=t").status_code == 303
    r = c.post(
        "/wizard", data={"mode": "url", "text": "https://dummyjson.com/users?limit=50&skip=0"}, headers=HX
    )
    url = r.headers["hx-push-url"]
    assert "50 record(s) at &#39;users&#39;" in r.text
    r = c.post(
        url, data={"step": "records", "stream": "users", "records": "users", "action": "preview"}, headers=HX
    )
    assert "50 record(s)" in r.text
    r = c.post(url, data={"step": "integrity", "stream": "users", "pii__email": "hash"}, headers=HX)
    r = c.get(f"{url}?step=request")
    r = c.post(url, data={"step": "review", "action": "save_run", "yaml": ""}, headers=HX)
    job = r.headers["hx-redirect"].rsplit("/", 1)[1]
    deadline = time.monotonic() + 120
    body: dict = {}
    while time.monotonic() < deadline:
        body = c.get(f"/api/runs/{job}").json()
        if not body.get("running"):
            break
        time.sleep(0.2)
    unit = body["summary"]["units"][0]
    assert unit["status"] == "committed" and unit["counts"]["written"] >= 200, unit
    events = [
        json.loads(x[6:])["event"]
        for x in c.get(f"/jobs/{job}/events").text.splitlines()
        if x.startswith("data: ")
    ]
    assert events.count("page") >= 4 and events[-1] == "job.done"
    saved = (tmp_path / "sources" / "dummyjson.yaml").read_text(encoding="utf-8")
    assert "offset_limit" in saved and "email: hash" in saved
