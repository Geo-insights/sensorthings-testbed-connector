"""rank_measures with a site, checked through a real MCP client against the output schema.

protects: a site where a whitelisted layer applies is answered as permit_or_assessment_needed
          with the catalogue's rule, and the order is that of the same buurt without the layer
          (owner decision 2026-12-10);
          the errors migration 071 raises on purpose (P0002 as HTTP 500, 22023 as HTTP 400)
          reach the caller as buurt_not_found / invalid_buurt_code, not as an outage, and
          mistyped codes do not open the Supabase breaker for every caller
fails_when: a constraint drops or lowers a measure, the structured output does not validate,
            an unknown buurt says "retry after 30 seconds", or the breaker opens
no_claim: production data (the synthetic buurt BU05990999 exists only in the fakes)
"""

from __future__ import annotations

from typing import Any

import jsonschema
import mcp_fakes
import pytest
from conftest import Target, error_body

from mcp_server import server

pytestmark = [pytest.mark.asyncio, pytest.mark.inprocess_only]

_BIOSWALE = "bioswale-street"


async def _rank(target: Target, args: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
    async with target.client(headers=target.premium_headers) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        # The fake measures score flood and heat only: with the flood profile they are ranked.
        result = await client.call_tool("rank_measures", {"gemeente_code": "GM0599", "goal": "flood",
                                                          "policy_profile": "Flood-focused", **args})
    return result, tools["rank_measures"].output_schema


async def test_an_applying_layer_names_the_constraint_and_the_catalogue_rule(
    fakes: Target, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The same buurt without the layer, so the same heat, trees and surface.
    monkeypatch.setattr(mcp_fakes, "LAYER_APPLIES", False)
    plain, _ = await _rank(fakes, {"buurt_code": mcp_fakes.SITE_BUURT})
    monkeypatch.setattr(mcp_fakes, "LAYER_APPLIES", True)
    server.clear_caches()
    sited, schema = await _rank(fakes, {"buurt_code": mcp_fakes.SITE_BUURT})
    assert not sited.is_error, sited.content
    data = sited.structured_content
    jsonschema.validate(data, schema)

    assert data["context_used"]["site"] == "buurt"
    layers = {layer["code"]: layer for layer in data["context_used"]["site_detail"]["layers"]}
    assert layers["groundwater_protection"]["status"] == "applies"
    assert (layers["monument_zone"]["coverage"], layers["monument_zone"]["status"]) == ("none", "not_evaluated")

    measures = {m["slug"]: m for m in data["measures"]}
    assert {_BIOSWALE, "extensive-green-roof"} <= set(measures)
    assert {m["feasibility"] for m in data["measures"]} == {"permit_or_assessment_needed"}
    [bioswale] = measures[_BIOSWALE]["constraints"]
    assert (bioswale["code"], bioswale["buurt_share"], bioswale["compatibility"], bioswale["explanation"]) == \
        ("groundwater_protection", 0.25, "incompatible", "No infiltration in protection zone")
    # A measure without a rule for the layer still needs the permit or assessment.
    assert measures["extensive-green-roof"]["constraints"][0]["compatibility"] is None

    # Information only: the same order and the same scores as without the protected area.
    assert {m["feasibility"] for m in plain.structured_content["measures"]} == {"not_evaluated"}
    assert data["context_used"]["place_need"] == "used" and data["place"]["area_code"] == mcp_fakes.SITE_BUURT
    key = [(m["slug"], m["final_score"]) for m in plain.structured_content["measures"]]
    assert [(m["slug"], m["final_score"]) for m in data["measures"]] == key


async def test_a_point_in_the_layer_applies_at_the_point(fakes: Target) -> None:
    lat, lon = mcp_fakes.SITE_POINT
    result, schema = await _rank(fakes, {"lat": lat, "lon": lon})
    assert not result.is_error, result.content
    jsonschema.validate(result.structured_content, schema)
    constraint = next(m for m in result.structured_content["measures"] if m["slug"] == _BIOSWALE)["constraints"][0]
    assert (constraint["code"], constraint["at_point"]) == ("groundwater_protection", True)


async def test_unknown_buurt_codes_are_not_found_and_leave_the_breaker_closed(fakes: Target) -> None:
    for i in range(7):  # more than the breaker's threshold of consecutive failures
        result, _ = await _rank(fakes, {"buurt_code": f"BU0599990{i}"})
        assert result.is_error
        body = error_body(result)
        assert (body["error"], body["retryable"]) == ("buurt_not_found", False)
    after, _ = await _rank(fakes, {})
    assert not after.is_error, after.content


async def test_a_lettered_buurt_code_is_a_valid_code(fakes: Target) -> None:
    """Amsterdam's codes have letters (BU0363AD01): this one is refused only because the fakes lack it."""
    result, _ = await _rank(fakes, {"buurt_code": "BU0363AD01"})
    assert error_body(result)["error"] == "buurt_not_found"


@pytest.mark.parametrize(("args", "level"), [({}, "gemeente"), ({"buurt_code": "BU05990110"}, "buurt")])
async def test_the_place_validates_and_every_point_adds_up(fakes: Target, args: dict[str, Any], level: str) -> None:
    result, schema = await _rank(fakes, args)
    assert not result.is_error, result.content
    data = result.structured_content
    jsonschema.validate(data, schema)
    assert (data["place"]["level"], data["context_used"]["place_need"]) == (level, "used")
    for m in data["measures"]:
        points = (m["place_adjustment"] or {}).get("points", 0)
        assert sum(c["contribution"] for c in m["contributions"]) + points == pytest.approx(m["final_score"], abs=0.5)
