"""Fixes from the first local test round (2026-12-07), checked through a real MCP client.

protects: rank_measures says which goal it used; readings carry a display unit next to
          the UCUM code; the measure search filters by keyword (the fake now applies the
          filter PostgREST applies); data_completeness is a percentage, as in production;
          GET /mcp is refused (stateless: no server-to-client stream)
fails_when: a model has to guess the goal, prints "31 Cel", or a fake hides a filter bug
no_claim: production data (round 2 checks it with the real FROST and Supabase)
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from conftest import Target

pytestmark = [pytest.mark.asyncio, pytest.mark.inprocess_only]


async def _structured(target: Target, tool: str, args: dict[str, Any], *, premium: bool = False) -> Any:
    async with target.client(headers=target.premium_headers if premium else None) as client:
        result = await client.call_tool(tool, args)
    assert not result.is_error, result
    return result.structured_content


async def test_rank_measures_echoes_the_goal(fakes: Target) -> None:
    data = await _structured(fakes, "rank_measures", {"gemeente_code": "GM0599", "goal": "heat"}, premium=True)
    assert data["goal"] == "heat"
    assert data["goal_boosted"] is True
    assert data["policy_profile"] == "Balanced"


async def test_rank_measures_without_a_goal(fakes: Target) -> None:
    data = await _structured(fakes, "rank_measures", {"gemeente_code": "GM0599"}, premium=True)
    assert data["goal"] is None
    assert data["goal_boosted"] is False


async def test_goal_without_a_profile_weight_is_not_boosted(fakes: Target) -> None:
    """No profile weighs social, and rank-v2 has no social criterion: the order is the profile's own."""
    data = await _structured(fakes, "rank_measures", {"gemeente_code": "GM0599", "goal": "social"},
                             premium=True)
    assert data["goal"] == "social"
    assert data["goal_boosted"] is False
    assert any("'social' has no weight" in c for c in data["caveats"])


async def test_latest_readings_carry_a_display_unit(fakes: Target) -> None:
    data = await _structured(fakes, "get_latest_readings", {"lat": 51.93, "lon": 4.45, "radius_km": 10})
    units = {r["unit"]: r["unit_display"] for r in data["readings"]}
    assert units["Cel"] == "\u00b0C"
    assert units["ug/m3"] == "\u00b5g/m\u00b3"


async def test_history_readings_carry_a_display_unit(fakes: Target) -> None:
    import datetime as dt

    start = (dt.datetime.now(dt.UTC) - dt.timedelta(days=1)).strftime("%Y-%m-%dT00:00:00Z")
    data = await _structured(fakes, "get_readings_history",
                             {"lat": 51.93, "lon": 4.45, "parameter": "pm25", "start": start}, premium=True)
    readings = [r for s in data["stations"] for r in s["readings"]]
    assert readings
    assert {r["unit_display"] for r in readings} == {"\u00b5g/m\u00b3"}


@pytest.mark.parametrize(("keyword", "slugs"), [
    ("green roof", ["extensive-green-roof"]),
    ("Wadi", ["bioswale-street"]),         # name_nl
    ("vegetated", ["bioswale-street"]),    # description
    ("no such measure", []),
])
async def test_search_filters_by_keyword(fakes: Target, keyword: str, slugs: list[str]) -> None:
    data = await _structured(fakes, "search_bgi_measures", {"keyword": keyword})
    assert [m["slug"] for m in data["measures"]] == slugs


async def test_data_completeness_is_a_percentage(fakes: Target) -> None:
    data = await _structured(fakes, "get_measure_detail", {"measure_id_or_slug": "extensive-green-roof"})
    assert data["data_completeness"] == 88.8


async def test_get_on_mcp_is_refused(fakes: Target) -> None:
    """Stateless: no standalone SSE stream. 405 per the Streamable HTTP spec."""
    async with httpx.AsyncClient(timeout=10) as http:
        resp = await http.get(fakes.url, headers={**fakes.headers, "Accept": "text/event-stream"})
    assert resp.status_code == 405
    assert resp.headers["allow"] == "POST"


async def test_no_session_id_is_issued(fakes: Target) -> None:
    body = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
    async with httpx.AsyncClient(timeout=10) as http:
        resp = await http.post(fakes.url, json=body, headers={
            **fakes.headers, "Accept": "application/json, text/event-stream"})
    assert resp.status_code == 200
    assert "mcp-session-id" not in resp.headers
