"""Samen Meten Thing discovery when a RIVM /Things page fails (#49).

Discovery pages through RIVM's /Things (about 126 pages of 100). It used to
stop at the first page that failed its client retries and keep the Things of
the pages before it; it ran only while no Things were known, so the rest were
not polled until the process restarted. Now a failed page is requested again
after a pause, and a discovery that still stops early is redone next cycle.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from typing import Any

import pytest

import app.services.samen_meten_source as samen_meten_source
from app.services.samen_meten_source import SamenMetenPollingSource

FIRST = "/Things?$expand=Locations,Datastreams($expand=ObservedProperty)&$top=100"
SECOND = FIRST + "&$skip=100"
THIRD = FIRST + "&$skip=200"
PAGES = [FIRST, SECOND, THIRD]


def _thing(thing_id: int) -> dict[str, Any]:
    return {"@iot.id": thing_id, "name": f"LTD_{thing_id}",
            "Locations": [{"location": {"type": "Point", "coordinates": [4.3, 52.0]}}],
            "Datastreams": [{"@iot.id": thing_id * 10, "ObservedProperty": {"name": "pm2_5"}}]}


class _RivmClient:
    """RIVM: /Things in three pages of one Thing each, no new observations.

    ``failures[path]`` is how many times that page fails before it answers.
    """

    def __init__(self, failures: dict[str, int] | None = None) -> None:
        self.failures = dict(failures or {})
        self.things_calls: list[str] = []
        self.observation_calls: list[str] = []

    async def get(self, path: str, params: dict | None = None) -> dict:
        if not path.startswith("/Things"):
            self.observation_calls.append(path)
            return {"value": []}
        self.things_calls.append(path)
        if self.failures.get(path, 0) > 0:
            self.failures[path] -= 1
            raise TimeoutError
        page = PAGES.index(path)
        data: dict[str, Any] = {"value": [_thing(page + 1)]}
        if page + 1 < len(PAGES):
            data["@iot.nextLink"] = samen_meten_source.settings.samen_meten_api_url + PAGES[page + 1]
        return data


@pytest.fixture
def source(monkeypatch) -> SamenMetenPollingSource:
    monkeypatch.setattr(samen_meten_source, "_DISCOVERY_RETRY_SECONDS", 0)
    monkeypatch.setattr(
        samen_meten_source, "settings",
        dataclasses.replace(samen_meten_source.settings, samen_meten_max_things=0),
    )
    return SamenMetenPollingSource()


def _cycle(source: SamenMetenPollingSource) -> list[Any]:
    async def run() -> list[Any]:
        return [reading async for batch in source._do_fetch_reading_batches() for reading in batch]

    return asyncio.run(run())


def test_a_page_that_fails_once_still_yields_every_thing(source, caplog):
    """protects=#49: a RIVM /Things page that times out is requested again, so every Thing is discovered;
    fails_when=discovery stops at the failed page and polls the Things of the pages before it;
    no_claim=RIVM's paging beyond @iot.nextLink."""
    source._client = _RivmClient({SECOND: 1})

    with caplog.at_level(logging.INFO, logger="connector.samen_meten"):
        asyncio.run(source._discover_things())

    assert sorted(source._discovered_things) == [1, 2, 3]
    assert source._discovery_partial is False
    assert source._client.things_calls == [FIRST, SECOND, SECOND, THIRD]
    assert "attempt 1 of 4" in caplog.text
    assert "3 Things discovered (3 pages)" in caplog.text


def test_a_partial_discovery_runs_again_next_cycle(source, caplog):
    """protects=#49: when a page fails every attempt, the Things found so far are polled and the next cycle
    discovers again, until a discovery is complete;
    fails_when=a partial Thing list is kept until the process restarts;
    no_claim=how many attempts RIVM needs."""
    client = _RivmClient({SECOND: samen_meten_source._DISCOVERY_PAGE_ATTEMPTS})
    source._client = client

    with caplog.at_level(logging.WARNING, logger="connector.samen_meten"):
        _cycle(source)

    assert sorted(source._discovered_things) == [1]
    assert source._discovery_partial is True
    assert client.things_calls == [FIRST] + [SECOND] * samen_meten_source._DISCOVERY_PAGE_ATTEMPTS
    assert client.observation_calls == ["/Datastreams(10)/Observations"]
    assert "stopped at page 2" in caplog.text and "discovering again next cycle" in caplog.text

    client.things_calls.clear()
    client.observation_calls.clear()
    _cycle(source)

    assert sorted(source._discovered_things) == [1, 2, 3]
    assert source._discovery_partial is False
    assert client.things_calls == PAGES
    assert sorted(client.observation_calls) == [f"/Datastreams({n})/Observations" for n in (10, 20, 30)]

    client.things_calls.clear()
    _cycle(source)

    assert client.things_calls == []


def test_a_response_that_is_not_an_object_is_requested_again(source):
    """protects=#49: an unusable /Things answer counts as a failed attempt, not as the end of the Things;
    fails_when=discovery stops at an answer that is not a JSON object;
    no_claim=what RIVM sends in such a case."""

    class _OddOnce(_RivmClient):
        async def get(self, path: str, params: dict | None = None) -> Any:
            if path == SECOND and not self.things_calls.count(SECOND):
                self.things_calls.append(path)
                return []
            return await super().get(path, params)

    source._client = _OddOnce()

    asyncio.run(source._discover_things())

    assert sorted(source._discovered_things) == [1, 2, 3]
    assert source._discovery_partial is False
