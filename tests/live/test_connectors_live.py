"""Every example connector against its real public API (plan §7). Run with: pytest -m live"""

from __future__ import annotations

import asyncio
import os

import pytest

from due.errors import RateLimitedError
from due.preview import preview
from due.spec.loader import load_project
from tests.conftest import CONNECTORS

pytestmark = pytest.mark.live

# (source.stream, expected field in the first record, records to fetch, env var that must be set)
CASES = [
    ("countries.countries", "code", 20, None),
    ("ecb.eurofxref_daily", "currency", 10, None),
    ("github.issues", "number", 10, None),
    ("hackernews.top_story_ids", "id", 20, None),
    ("hackernews.stories", "title", 3, None),
    ("usgs.earthquakes", "properties", 10, None),
    ("jsonplaceholder.posts", "userId", 60, None),  # 3 pages via Link header
    ("dummyjson.products", "price", 120, None),  # 3 pages via skip/limit
    ("pokeapi.pokemon", "url", 50, None),  # next-URL
    ("rickandmorty.characters", "species", 45, None),  # 3 pages via page number
    ("wikipedia.recent_changes", "rcid", 120, None),  # 3 pages via cursor
    ("stackexchange.questions", "question_id", 60, None),  # page/pagesize + backoff field
    ("openmeteo.forecast", "hourly", 1, None),  # matrix partition
    ("nasa.apod", "date", 2, None),  # api key in query (DEMO_KEY)
    ("nyc311.service_requests", "unique_key", 50, None),  # CSV
    ("dneonline.add", "AddResult", 1, None),  # SOAP
    ("restcountries.countries", "cca3", 20, "RESTCOUNTRIES_API_KEY"),
]


@pytest.mark.parametrize(("selection", "field", "limit", "needs"), CASES, ids=[c[0] for c in CASES])
def test_connector_live(selection: str, field: str, limit: int, needs: str | None) -> None:
    if needs and not os.environ.get(needs):
        pytest.skip(f"{needs} is not set")
    project = load_project(CONNECTORS, "dev")
    try:
        result = asyncio.run(preview(project, selection, limit=limit))
    except RateLimitedError as exc:  # a shared quota (e.g. NASA's DEMO_KEY) is used up: not DUE's fault
        pytest.skip(f"rate limited by the API for another {exc.wait:.0f}s")
    assert len(result.records) == limit, f"expected {limit} records, got {len(result.records)}"
    assert field in result.records[0], f"{field!r} not in {list(result.records[0])[:10]}"
    if selection == "dneonline.add":
        assert result.records[0]["AddResult"] == "42"  # 40 + 2, decoded from the SOAP envelope
