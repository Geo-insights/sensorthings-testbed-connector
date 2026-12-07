"""The tool contract: what tools/list promises, and that every tool keeps that promise.

protects: tool names, schemas and descriptions (snapshot), annotations, outputSchema,
          structuredContent validating against its outputSchema on a real call
fails_when: a tool, parameter or description changes without the snapshot being updated
            in the same commit (so the change is visible in review), a result that does not
            match its own schema
no_claim: the quality of the data behind the tools

Update the snapshot on purpose with: MCP_UPDATE_SNAPSHOTS=1 python -m pytest tests/mcp_contract
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from conftest import Target
from mcp.client.client import Client

pytestmark = pytest.mark.asyncio

SNAPSHOT = Path(__file__).parent.parent / "snapshots" / "mcp_tools_list.json"

# One realistic, valid call per tool. Every tool must appear here (checked below).
HAPPY_CALLS: dict[str, dict[str, Any]] = {
    "list_sources": {},
    "get_parameters": {},
    "get_data_freshness": {},
    "get_latest_readings": {"lat": 51.9225, "lon": 4.47917, "radius_km": 10, "parameter": "pm25"},
    "get_readings_history": {"lat": 51.9225, "lon": 4.47917, "parameter": "pm25",
                             "start": "2026-12-01T00:00:00Z", "end": "2026-12-02T00:00:00Z"},
    "search_bgi_measures": {"goal": "heat", "limit": 5},
    "get_measure_detail": {"measure_id_or_slug": "extensive-green-roof"},
    "get_policy_requirements": {"gemeente_code_or_name": "GM0599"},
    "lookup_municipality": {"name": "Rotterdam"},
    "rank_measures": {"gemeente_code": "GM0599", "policy_profile": "Balanced", "limit": 5},
    "get_context_summary": {"lat": 51.9225, "lon": 4.47917},
    "compare_measures": {"measure_slugs": ["extensive-green-roof", "bioswale-street"]},
}


# Known gaps, each closed by a later phase of the release checklist. Remove a name here
# when its gap is fixed; the strict xfail makes a fixed gap fail until it is removed.
NO_OUTPUT_SCHEMA = {"get_measure_detail"}  # returns a JSON string today (phase 2)


def _snapshot_of(tools: list[Any]) -> list[dict[str, Any]]:
    return [t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in sorted(tools, key=lambda t: t.name)]


async def _tools(client: Client) -> list[Any]:
    return list((await client.list_tools()).tools)


@pytest.mark.inprocess_only
async def test_tools_list_matches_snapshot(mcp_target: Target) -> None:
    async with mcp_target.client() as client:
        current = _snapshot_of(await _tools(client))
    if os.environ.get("MCP_UPDATE_SNAPSHOTS") == "1" or not SNAPSHOT.exists():
        SNAPSHOT.parent.mkdir(parents=True, exist_ok=True)
        SNAPSHOT.write_text(json.dumps(current, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    expected = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    assert current == expected, (
        "tools/list changed. If intended, run with MCP_UPDATE_SNAPSHOTS=1 and commit "
        "tests/snapshots/mcp_tools_list.json with the change."
    )


async def test_every_tool_has_a_happy_call(mcp_target: Target) -> None:
    async with mcp_target.client() as client:
        assert {t.name for t in await _tools(client)} == set(HAPPY_CALLS)


async def test_every_tool_is_annotated_read_only(mcp_target: Target) -> None:
    async with mcp_target.client() as client:
        tools = await _tools(client)
    for tool in tools:
        assert tool.annotations is not None, tool.name
        assert tool.annotations.read_only_hint is True, tool.name
        assert tool.annotations.destructive_hint is False, tool.name
        assert tool.annotations.open_world_hint is True, tool.name
        assert tool.title, tool.name


def _describes_the_result(schema: dict[str, Any] | None) -> bool:
    """A schema that names the result's fields, not the SDK's wrapper around a bare string."""
    if not schema:
        return False
    props = schema.get("properties") or {}
    return set(props) != {"result"} or props["result"].get("type") != "string"


async def test_every_tool_declares_an_output_schema(mcp_target: Target) -> None:
    async with mcp_target.client() as client:
        missing = {t.name for t in await _tools(client) if not _describes_the_result(t.output_schema)}
    assert missing == NO_OUTPUT_SCHEMA


def _happy_params() -> list[Any]:
    return [
        pytest.param(name, marks=pytest.mark.xfail(strict=True, reason="no outputSchema yet"))
        if name in NO_OUTPUT_SCHEMA else name
        for name in sorted(HAPPY_CALLS)
    ]


@pytest.mark.inprocess_only
@pytest.mark.parametrize("name", _happy_params())
async def test_happy_call_returns_valid_structured_content(mcp_target: Target, name: str) -> None:
    async with mcp_target.client(headers=mcp_target.premium_headers or mcp_target.headers) as client:
        tools = {t.name: t for t in await _tools(client)}
        result = await client.call_tool(name, HAPPY_CALLS[name])
    assert not result.is_error, result.content
    assert result.structured_content is not None, name
    assert _describes_the_result(tools[name].output_schema), name
    jsonschema.validate(result.structured_content, tools[name].output_schema)
    # The text block carries the same result for clients without structured output.
    assert result.content and json.loads(result.content[0].text) == result.structured_content  # type: ignore[union-attr]
