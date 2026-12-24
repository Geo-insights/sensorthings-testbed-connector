"""Sensor sources under partial outage: one slow or silent source never sinks the answer.

protects: per-source time budget, parallel fan-out, honest per-source status, the
          /freshness HTTP endpoint, the all-sources-down error
fails_when: a slow source holds up get_data_freshness or list_sources, a silent source
            is reported as unreachable (or the other way round), /freshness errors out
no_claim: real FROST query plans (the 24-hour bound is what keeps them fast; see
          tools.get_data_freshness)
"""

from __future__ import annotations

import dataclasses
import time
from collections.abc import Iterator

import httpx
import pytest
from conftest import Target, error_body

pytestmark = [pytest.mark.asyncio, pytest.mark.inprocess_only]


@pytest.fixture
def short_budget(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A 0.5 s per-source budget, so a slow source costs the test half a second."""
    from mcp_server import tools

    monkeypatch.setattr(tools, "settings", dataclasses.replace(tools.settings, source_timeout_seconds=0.5))
    yield


async def _structured(target: Target, tool: str) -> dict:  # type: ignore[type-arg]
    async with target.client() as client:
        result = await client.call_tool(tool, {})
    assert not result.is_error, result.content
    return result.structured_content  # type: ignore[return-value]


async def test_freshness_statuses(fakes: Target) -> None:
    by_source = {e["source"]: e for e in (await _structured(fakes, "get_data_freshness"))["sources"]}
    assert by_source["luchtmeetnet"]["status"] == "fresh"
    sc = by_source["sensor_community"]
    assert sc["status"] == "offline"  # its last observation is 3 days old
    assert sc["latest_observation"] and sc["age_seconds"] >= 3 * 86_400 - 60  # the date, from its datastreams
    assert by_source["levellog"]["status"] == "no_data"  # no stations at all
    assert by_source["samen_meten"]["fresh_within_seconds"] == 6 * 3600
    assert by_source["knmi_weather"]["source_attribution"].startswith("Data: KNMI")


async def test_freshness_query_is_bounded_to_24_hours(fakes: Target) -> None:
    await _structured(fakes, "get_data_freshness")
    assert fakes.frost is not None
    obs = [r for r in fakes.frost.requests if r.url.path.endswith("/Observations")]
    assert obs and all("phenomenonTime ge " in str(httpx.QueryParams(r.url.query).get("$filter")) for r in obs)


async def test_slow_source_does_not_hold_up_freshness(fakes: Target, short_budget: None) -> None:
    assert fakes.frost is not None
    fakes.frost.delays.append(("properties/source eq 'luchtmeetnet'", 10.0))
    start = time.monotonic()
    by_source = {e["source"]: e for e in (await _structured(fakes, "get_data_freshness"))["sources"]}
    assert time.monotonic() - start < 3.0
    assert by_source["luchtmeetnet"]["status"] == "unreachable"
    assert by_source["luchtmeetnet"]["error"] == "timeout"
    assert by_source["knmi_weather"]["status"] == "fresh"


async def test_slow_source_is_listed_as_unavailable(fakes: Target, short_budget: None) -> None:
    assert fakes.frost is not None
    fakes.frost.delays.append(("properties/source eq 'sensor_community'", 10.0))
    sources = {s["name"]: s for s in (await _structured(fakes, "list_sources"))["sources"]}
    assert sources["sensor_community"]["available"] is False
    assert sources["sensor_community"]["station_count"] is None
    assert sources["luchtmeetnet"]["station_count"] == 1
    assert sources["luchtmeetnet"]["datastream_count"] == 2


async def test_list_sources_lists_every_known_source(fakes: Target) -> None:
    from mcp_server.sources import SOURCES

    names = {s["name"] for s in (await _structured(fakes, "list_sources"))["sources"]}
    assert names == {s.key for s in SOURCES}


async def test_frost_down_is_a_retryable_error(fakes: Target) -> None:
    assert fakes.frost is not None
    fakes.frost.fail = "connect"
    async with fakes.client() as client:
        result = await client.call_tool("get_data_freshness", {})
    body = error_body(result)
    assert body["error"] == "sensor_data_unavailable"
    assert body["retryable"] is True


async def test_freshness_http_endpoint_answers_json(fakes: Target) -> None:
    async with httpx.AsyncClient() as http:
        resp = await http.get(fakes.url.rsplit("/mcp", 1)[0] + "/freshness")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert {"source", "status"} <= set(body["sources"][0])
