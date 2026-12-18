"""Injection gate: no tool argument changes the query the server sends upstream.

protects: every free-text argument (see the audit table in mcp_server/validation.py)
fails_when: a value with PostgREST/OData/LIKE syntax reaches an upstream unchecked, or
            a malformed reference is reported as a server fault instead of not_found
no_claim: the upstream's own parsing (the fakes record requests; they do not parse SQL)
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from conftest import Target, error_body

pytestmark = [pytest.mark.asyncio, pytest.mark.inprocess_only]

NASTY = [
    "x,slug.neq.y",            # PostgREST logic-tree injection (the 2026-12-01 finding)
    "a)or(1.eq.1",
    "%", "_", "*", "\\", "'", '"', ";", "../etc/passwd",
    "' or 1 eq 1 or name eq '",  # OData
    "x" * 10_000,
    "😀",
    "   ",
]


async def _call(target: Target, tool: str, args: dict[str, Any], *, premium: bool = False) -> Any:
    async with target.client(headers=target.premium_headers if premium else None) as client:
        return await client.call_tool(tool, args)


def _supabase_params(target: Target) -> list[dict[str, list[str]]]:
    assert target.supabase is not None
    return [parse_qs(urlparse(str(r.url)).query) for r in target.supabase.requests]


@pytest.mark.parametrize("value", NASTY)
async def test_keyword_is_quoted_or_refused(fakes: Target, value: str) -> None:
    result = await _call(fakes, "search_bgi_measures", {"keyword": value})
    if result.is_error:
        assert error_body(result)["error"] == "invalid_keyword"
        return
    for params in _supabase_params(fakes):
        for clause in params.get("or", []):
            # Each ilike value is one double-quoted literal: the caller's text cannot
            # close the quote and add its own condition.
            inner = clause[1:-1]
            parts = inner.split(".ilike.")
            assert len(parts) == 4, clause  # name, name_nl, description: three conditions only


@pytest.mark.parametrize("value", [*NASTY, "water_retention,heat_mitigation", "eq.biodiversity"])
async def test_category_must_be_one_of_the_categories(fakes: Target, value: str) -> None:
    result = await _call(fakes, "search_bgi_measures", {"category": value})
    if value.strip() == "":
        assert not result.is_error  # blank = no filter
        return
    body = error_body(result)
    assert body["error"] == "invalid_category"
    assert "water_retention" in body["valid_values"]
    assert "permeable_surfaces" in body["valid_values"]


# Written out, not taken from mcp_server.validation.CATEGORIES: a category dropped there must fail here.
CATALOGUE_CATEGORIES = ["water_retention", "heat_mitigation", "surface_water", "biodiversity", "permeable_surfaces"]


@pytest.mark.parametrize("value", CATALOGUE_CATEGORIES)
async def test_every_category_is_accepted_and_forwarded(fakes: Target, value: str) -> None:
    """fails_when: a category the catalogue uses is refused or not passed on as one eq. filter
    (fix 15: permeable_surfaces, three measures after platform migration 088)."""
    result = await _call(fakes, "search_bgi_measures", {"category": value})
    assert not result.is_error
    sent = [p["category"] for p in _supabase_params(fakes) if "category" in p]
    assert sent == [[f"eq.{value}"]]


@pytest.mark.parametrize("value", [*NASTY, "Balanced,Cost-efficient"])
async def test_policy_profile_must_be_a_profile(fakes: Target, value: str) -> None:
    result = await _call(fakes, "rank_measures", {"gemeente_code": "GM0599", "policy_profile": value}, premium=True)
    if value.strip() == "":
        assert not result.is_error  # blank = the default profile
        return
    assert error_body(result)["error"] == "invalid_policy_profile"


@pytest.mark.parametrize("value", [v for v in NASTY if v != "x" * 10_000] + ["Extensive Green Roof", "x" * 81])
async def test_measure_reference_not_a_slug_or_uuid_is_not_found_without_a_query(fakes: Target, value: str) -> None:
    result = await _call(fakes, "get_measure_detail", {"measure_id_or_slug": value})
    body = error_body(result)
    assert body["error"] == "measure_not_found"
    assert "search_bgi_measures" in body["fix"]
    assert fakes.supabase is not None and fakes.supabase.requests == []


@pytest.mark.parametrize("value", ["x" * 36, "11111111-1111-4111-8111-11111111111"])
async def test_a_36_character_non_uuid_is_looked_up_as_a_slug(fakes: Target, value: str) -> None:
    """2026-12-01: these went out as id=eq.<text>, PostgREST refused them (400) and the
    tool said the catalog was unreachable. Now they are slugs, and simply not found."""
    result = await _call(fakes, "get_measure_detail", {"measure_id_or_slug": value})
    assert error_body(result)["error"] == "measure_not_found"
    assert fakes.supabase is not None
    assert all("id" not in parse_qs(urlparse(str(r.url)).query) for r in fakes.supabase.requests)


async def test_measure_by_uuid_still_works(fakes: Target) -> None:
    result = await _call(fakes, "get_measure_detail", {"measure_id_or_slug": "11111111-1111-4111-8111-111111111111"})
    assert not result.is_error


@pytest.mark.parametrize("value", NASTY)
async def test_compare_reports_malformed_slugs_as_not_found(fakes: Target, value: str) -> None:
    result = await _call(fakes, "compare_measures", {"measure_slugs": ["extensive-green-roof", "bioswale-street", value]})
    assert not result.is_error
    if value.strip():
        assert len(result.structured_content["not_found"]) == 1
        assert len(result.structured_content["not_found"][0]) <= 64  # echoed, but cut short


@pytest.mark.parametrize("value", ["%", "_", "*", "Rotter%", "a\\b", "x;drop", "x" * 200, "'; select 1; --"])
async def test_municipality_names_cannot_be_wildcards(fakes: Target, value: str) -> None:
    for tool, args, premium in (("lookup_municipality", {"name": value}, False),
                                ("lookup_municipality", {"province": value}, False),
                                ("get_policy_requirements", {"gemeente_code_or_name": value}, True)):
        result = await _call(fakes, tool, args, premium=premium)
        assert error_body(result)["error"] in ("invalid_name", "invalid_province", "invalid_municipality"), (tool, value)
    assert fakes.supabase is not None and fakes.supabase.requests == []


@pytest.mark.parametrize("name", ["'s-Gravenhage", "Bergen (NH.)", "Súdwest-Fryslân", "Rotter"])
async def test_real_municipality_names_pass(fakes: Target, name: str) -> None:
    result = await _call(fakes, "lookup_municipality", {"name": name})
    assert not result.is_error


@pytest.mark.parametrize("value", ["GM05990", "0599", "GM059X", "GM0599' or 1=1", ""])
async def test_rank_needs_a_cbs_code(fakes: Target, value: str) -> None:
    result = await _call(fakes, "rank_measures", {"gemeente_code": value}, premium=True)
    assert error_body(result)["error"] == "invalid_gemeente_code"


@pytest.mark.parametrize("value", NASTY)
async def test_policy_measure_slug_is_checked(fakes: Target, value: str) -> None:
    result = await _call(fakes, "get_policy_requirements",
                         {"gemeente_code_or_name": "GM0599", "measure_slug": value}, premium=True)
    if not value.strip():
        assert not result.is_error
        return
    assert error_body(result)["error"] == "measure_not_found"


@pytest.mark.parametrize("value", ["pm25' or 1 eq 1", "temperature)", "x" * 500])
async def test_unknown_parameter_never_reaches_frost(fakes: Target, value: str) -> None:
    result = await _call(fakes, "get_latest_readings", {"lat": 51.92, "lon": 4.47, "parameter": value})
    assert error_body(result)["error"] == "invalid_parameter"
    assert fakes.frost is not None and fakes.frost.requests == []


async def test_error_messages_do_not_echo_huge_input(fakes: Target) -> None:
    result = await _call(fakes, "search_bgi_measures", {"category": "c" * 10_000})
    assert len(result.content[0].text) < 2_000  # type: ignore[union-attr]
