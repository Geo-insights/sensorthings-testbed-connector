"""Contract: outages, through the real server with the official client.

protects: one upstream down leaves the other's tools working; FROST down opens its
          breaker, which then fails fast with retry_after and closes again after a good
          probe; a source that keeps timing out gets its own breaker and stops costing
          the time budget, while the other sources and tools carry on; cached overviews
          spare FROST; the transport is stateless
fails_when: one slow source opens the breaker for every FROST tool, a breaker never
            closes, a cache answers across tests or never answers at all
no_claim: real network failure modes beyond what httpx raises (the fakes raise
          ConnectError, ReadTimeout and HTTP status errors)
"""

from __future__ import annotations

import dataclasses
import time
from collections.abc import Iterator

import httpx
import pytest
from conftest import Target, error_body
from test_tools_contract import HAPPY_CALLS

from mcp_server import server, tools

pytestmark = [pytest.mark.asyncio, pytest.mark.inprocess_only]

CATALOG_TOOLS = ["search_bgi_measures", "get_measure_detail", "compare_measures", "lookup_municipality"]
SENSOR_TOOLS = ["get_latest_readings", "get_parameters"]


async def _call(target: Target, name: str) -> object:
    async with target.client(headers=target.premium_headers or target.headers) as client:
        return await client.call_tool(name, HAPPY_CALLS[name])


@pytest.fixture
def short_budget(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(tools, "settings", dataclasses.replace(tools.settings, source_timeout_seconds=0.5))
    yield


# -- One upstream down, the other carries on -----------------------------------------


@pytest.mark.parametrize("failure", ["connect", "timeout", "http_503"])
async def test_supabase_down_leaves_the_sensor_tools_working(fakes: Target, failure: str) -> None:
    # The fake Supabase also serves the JWKS: one call first, so the signing keys are
    # cached (as they are in production) and the login does not depend on it.
    assert not (await _call(fakes, "get_parameters")).is_error
    fakes.supabase.fail = failure
    for name in CATALOG_TOOLS:
        body = error_body(await _call(fakes, name))
        assert body["retryable"] is True, (name, body)
    for name in SENSOR_TOOLS:
        assert not (await _call(fakes, name)).is_error, name


@pytest.mark.parametrize("failure", ["connect", "timeout", "http_503"])
async def test_frost_down_leaves_the_catalog_tools_working(fakes: Target, failure: str) -> None:
    fakes.frost.fail = failure
    body = error_body(await _call(fakes, "get_latest_readings"))
    assert body["retryable"] is True
    for name in CATALOG_TOOLS:
        assert not (await _call(fakes, name)).is_error, name


# -- FROST breaker: open, fail fast, close again -------------------------------------


async def test_frost_breaker_fails_fast_then_recovers(fakes: Target) -> None:
    frost = server._get_client()
    fakes.frost.fail = "connect"
    for _ in range(frost.breaker.threshold):
        await _call(fakes, "get_latest_readings")
    assert frost.breaker.is_open

    fakes.frost.fail = None  # FROST is back, but the breaker does not know yet
    sent = len(fakes.frost.requests)
    body = error_body(await _call(fakes, "get_latest_readings"))
    assert body["error"] == "sensor_data_unavailable" or "circuit" in body["error"], body
    assert body["retryable"] is True and body.get("retry_after_seconds", 0) > 0, body
    assert len(fakes.frost.requests) == sent  # failed fast: FROST was not asked

    frost.breaker._open_since = time.monotonic() - frost.breaker.cooldown - 1  # cooldown over
    assert not (await _call(fakes, "get_latest_readings")).is_error  # the probe succeeds
    assert not frost.breaker.is_open


# -- A source that keeps timing out ----------------------------------------------------


async def test_a_slow_source_gets_its_own_breaker(fakes: Target, short_budget: None) -> None:
    frost = server._get_client()
    fakes.frost.delays.append(("properties/source eq 'luchtmeetnet'", 10.0))
    threshold = frost.source_breaker("luchtmeetnet").threshold
    for _ in range(threshold):
        server.clear_caches()
        result = await _call(fakes, "get_data_freshness")
        status = {e["source"]: e["status"] for e in result.structured_content["sources"]}
        assert status["luchtmeetnet"] == "unreachable"
    assert frost.source_breaker("luchtmeetnet").is_open
    assert not frost.breaker.is_open  # FROST as a whole is fine

    # Now the slow source is skipped at once: no half-second wait for it.
    server.clear_caches()
    started = time.monotonic()
    result = await _call(fakes, "get_data_freshness")
    assert time.monotonic() - started < 0.45
    status = {e["source"]: e["status"] for e in result.structured_content["sources"]}
    assert status["luchtmeetnet"] == "unreachable" and status["knmi_weather"] == "fresh"
    assert not (await _call(fakes, "get_latest_readings")).is_error


# -- Caching ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["get_data_freshness", "list_sources"])
async def test_overviews_are_cached(fakes: Target, name: str) -> None:
    first = await _call(fakes, name)
    sent = len(fakes.frost.requests)
    second = await _call(fakes, name)
    assert len(fakes.frost.requests) == sent
    assert first.structured_content == second.structured_content


async def test_public_freshness_endpoint_reads_the_same_cache(fakes: Target) -> None:
    await _call(fakes, "get_data_freshness")
    sent = len(fakes.frost.requests)
    base = fakes.url.rsplit("/mcp", 1)[0]
    async with httpx.AsyncClient(timeout=10) as http:
        for _ in range(20):
            assert (await http.get(f"{base}/freshness")).status_code == 200
    assert len(fakes.frost.requests) == sent


async def test_catalog_reads_are_cached(fakes: Target) -> None:
    await _call(fakes, "get_measure_detail")
    sent = len(fakes.supabase.requests)
    await _call(fakes, "get_measure_detail")
    assert len(fakes.supabase.requests) == sent


async def test_a_partial_result_is_kept_briefly(fakes: Target, short_budget: None) -> None:
    fakes.frost.delays.append(("properties/source eq 'luchtmeetnet'", 10.0))
    await _call(fakes, "get_data_freshness")
    expires, _ = next(iter(server._results._entries.values()))
    assert expires - time.monotonic() <= server.settings.cache_partial_seconds + 1


# -- Stateless transport ----------------------------------------------------------------


async def test_no_session_is_kept(fakes: Target) -> None:
    headers = {**fakes.headers, "Accept": "application/json, text/event-stream"}
    async with httpx.AsyncClient(timeout=10) as http:
        init = await http.post(fakes.url, headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "contract-test", "version": "0"}},
        })
        assert init.status_code == 200
        assert "mcp-session-id" not in init.headers
        # A request on a fresh connection, without any session, is answered.
        call = await http.post(fakes.url, headers={**headers, "MCP-Protocol-Version": "2025-06-18"}, json={
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "get_parameters", "arguments": {}},
        })
        assert call.status_code == 200
        assert '"isError":false' in call.text.replace(" ", "")
