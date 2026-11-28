"""Contract tier (plan §7): every example connector replayed offline from its recorded real responses.

The cassettes live in `connectors/tests/cassettes/` and were made with `due test record <stream>`
(secrets redacted, PII protected). Replay serves only recorded responses, so nothing goes to the network.
A failure means the engine no longer extracts the same records from the same API responses.
Re-record a cassette when an API changes: `due test record <source.stream> -C connectors --pages 2`.
"""

from __future__ import annotations

import asyncio

import pytest

from due.devx.cassette import all_cassettes, replay
from due.spec.loader import load_project
from tests.conftest import CONNECTORS

pytestmark = pytest.mark.contract

PROJECT = load_project(CONNECTORS, "dev")
SELECTIONS = all_cassettes(PROJECT)


def test_every_connector_has_a_cassette() -> None:
    streams = {f"{s}.{n}" for s, src in PROJECT.sources.items() for n in src.streams}
    needs_key = {"restcountries.countries"}  # v5 needs a free key that CI does not have
    assert streams - needs_key <= set(SELECTIONS), sorted(streams - needs_key - set(SELECTIONS))


@pytest.mark.parametrize("selection", SELECTIONS)
def test_replay_matches_recording(selection: str) -> None:
    result = asyncio.run(replay(PROJECT, selection))
    assert result.passed, result.differences
    assert not result.unexpected, result.unexpected
