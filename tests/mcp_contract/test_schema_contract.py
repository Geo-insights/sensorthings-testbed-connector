"""Contract: the input schemas in tools/list tell the truth.

protects: every argument is described; numbers carry their limits and closed sets their
          enum; every ``examples`` value in a schema works when an agent copies it; a value
          outside a limit or enum gets the structured error (error, message, fix), not
          pydantic's text; NaN and Infinity are refused; points outside the Netherlands get
          outside_coverage; serverInfo.version and server.json's counts match the server
fails_when: a limit in mcp_server/params.py drifts from the check in the tool, an example
            stops working, a new argument has no description
no_claim: that the examples return data on a real deployment (the fakes hold Rotterdam
          and two measures; a staging run shows what the real data returns)
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import Target, error_body
from test_tools_contract import HAPPY_CALLS

from app.sta.canonical import CanonicalDatastream

pytestmark = pytest.mark.asyncio

SERVER_JSON = Path(__file__).resolve().parents[2] / "mcp_server" / "server.json"


async def _schemas(target: Target) -> dict[str, dict[str, Any]]:
    async with target.client() as client:
        return {t.name: t.input_schema for t in (await client.list_tools()).tools}


async def _call(target: Target, name: str, args: dict[str, Any]) -> Any:
    async with target.client(headers=target.premium_headers or target.headers) as client:
        return await client.call_tool(name, args)


def _properties(schemas: dict[str, dict[str, Any]]) -> list[tuple[str, str, dict[str, Any]]]:
    return [(tool, prop, spec) for tool, schema in sorted(schemas.items())
            for prop, spec in schema.get("properties", {}).items()]


def _is_number(spec: dict[str, Any]) -> bool:
    types = {spec.get("type")} | {o.get("type") for o in spec.get("anyOf", [])}
    return bool(types & {"number", "integer"})


# -- Shape of the schemas ------------------------------------------------------------


async def test_every_argument_is_described(mcp_target: Target) -> None:
    missing = [f"{t}.{p}" for t, p, spec in _properties(await _schemas(mcp_target))
               if len(spec.get("description", "")) < 10]
    assert missing == []


async def test_every_number_has_both_limits(mcp_target: Target) -> None:
    missing = [f"{t}.{p}" for t, p, spec in _properties(await _schemas(mcp_target))
               if _is_number(spec)
               and not (("minimum" in spec or "exclusiveMinimum" in spec) and "maximum" in spec)]
    assert missing == []


async def test_closed_sets_are_enums(mcp_target: Target) -> None:
    schemas = await _schemas(mcp_target)
    for tool, prop in [("search_bgi_measures", "goal"), ("search_bgi_measures", "category"),
                       ("rank_measures", "goal"), ("rank_measures", "policy_profile")]:
        assert schemas[tool]["properties"][prop].get("enum"), f"{tool}.{prop}"


async def test_category_enum_offers_every_catalogue_category(mcp_target: Target) -> None:
    """fails_when: a client cannot pick a category the catalogue uses (fix 15: permeable_surfaces)."""
    enum = (await _schemas(mcp_target))["search_bgi_measures"]["properties"]["category"]["enum"]
    assert {"water_retention", "heat_mitigation", "surface_water", "biodiversity", "permeable_surfaces"} <= set(enum)


# -- Examples work -------------------------------------------------------------------


def _example_cases() -> list[Any]:
    """(tool, property, example) for every example in params.py, found without a server."""
    import asyncio

    from mcp_server import server

    tools = asyncio.run(server.mcp.list_tools())
    cases = []
    for tool in sorted(tools, key=lambda t: t.name):
        for prop, spec in tool.input_schema.get("properties", {}).items():
            for example in spec.get("examples", []):
                cases.append(pytest.param(tool.name, prop, example, id=f"{tool.name}.{prop}={example!r}"))
    return cases


@pytest.mark.inprocess_only
@pytest.mark.parametrize(("tool", "prop", "example"), _example_cases())
async def test_every_example_works(fakes: Target, tool: str, prop: str, example: Any) -> None:
    result = await _call(fakes, tool, {**HAPPY_CALLS[tool], prop: example})
    assert not result.is_error, result.content


# -- Out of range gets the structured error ------------------------------------------


def _out_of_range_cases() -> list[Any]:
    import asyncio

    from mcp_server import server

    cases = []
    for tool in sorted(asyncio.run(server.mcp.list_tools()), key=lambda t: t.name):
        for prop, spec in tool.input_schema.get("properties", {}).items():
            low = spec.get("minimum", spec.get("exclusiveMinimum"))
            if low is not None:
                below = low if "exclusiveMinimum" in spec else (low - 1 if spec.get("type") == "integer" else low - 0.5)
                cases.append(pytest.param(tool.name, prop, below, spec, id=f"{tool.name}.{prop}={below}"))
            if "maximum" in spec:
                above = spec["maximum"] + 1
                cases.append(pytest.param(tool.name, prop, above, spec, id=f"{tool.name}.{prop}={above}"))
            for value in ("not-in-the-enum",) if spec.get("enum") else ():
                cases.append(pytest.param(tool.name, prop, value, spec, id=f"{tool.name}.{prop}={value}"))
    return cases


@pytest.mark.inprocess_only
@pytest.mark.parametrize(("tool", "prop", "value", "spec"), _out_of_range_cases())
async def test_outside_a_limit_is_a_structured_error(
    fakes: Target, tool: str, prop: str, value: Any, spec: dict[str, Any]
) -> None:
    result = await _call(fakes, tool, {**HAPPY_CALLS[tool], prop: value})
    if not result.is_error:
        # The one leniency: a limit above its maximum is capped, never exceeded.
        assert prop == "limit" and value > spec["maximum"], f"{tool}.{prop}={value} was accepted"
        items = [v for v in result.structured_content.values() if isinstance(v, list)]
        assert all(len(v) <= spec["maximum"] for v in items)
        return
    body = error_body(result)
    assert body["error"] and body["fix"], body
    assert body["retryable"] is False


# -- NaN and Infinity ------------------------------------------------------------------


def _sse_json(response: httpx.Response) -> dict[str, Any]:
    if response.headers.get("content-type", "").startswith("text/event-stream"):
        data = [line[5:].strip() for line in response.text.splitlines() if line.startswith("data:")]
        return dict(json.loads(data[-1]))
    return dict(response.json())


async def _raw_tools_call(target: Target, arguments_json: str) -> tuple[int, dict[str, Any]]:
    """tools/call with a hand-written arguments object (NaN is not JSON; no client sends it)."""
    headers = {**target.headers, "Accept": "application/json, text/event-stream",
               "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=30) as http:
        init = await http.post(target.url, headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "contract-test", "version": "0"}},
        })
        assert init.status_code == 200, init.text
        session = init.headers.get("mcp-session-id")
        if session:
            headers["Mcp-Session-Id"] = session
        headers["MCP-Protocol-Version"] = _sse_json(init)["result"]["protocolVersion"]
        await http.post(target.url, headers=headers,
                        json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        body = ('{"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": '
                '{"name": "get_latest_readings", "arguments": ' + arguments_json + "}}")
        response = await http.post(target.url, headers=headers, content=body)
        return response.status_code, _sse_json(response) if response.content else {}


@pytest.mark.inprocess_only
@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
@pytest.mark.parametrize("field", ["lat", "lon", "radius_km"])
async def test_nan_and_infinity_are_refused(fakes: Target, field: str, literal: str) -> None:
    args = {"lat": "51.92", "lon": "4.47", "radius_km": "10"}
    args[field] = literal
    status, reply = await _raw_tools_call(fakes, "{" + ", ".join(f'"{k}": {v}' for k, v in args.items()) + "}")
    assert status < 500
    if "error" in reply:  # refused while parsing: a JSON-RPC error
        return
    assert reply["result"]["isError"] is True, reply  # refused by the tool's range check


# -- Coverage --------------------------------------------------------------------------


@pytest.mark.inprocess_only
@pytest.mark.parametrize(("tool", "lat", "lon", "fix"), [
    ("get_latest_readings", 48.85, 2.35, "Use a point in the Netherlands"),
    ("get_latest_readings", 4.47, 51.92, "try lat=51.92, lon=4.47"),
    ("get_readings_history", 40.7, -74.0, "Use a point in the Netherlands"),
    ("get_context_summary", 54.5, 3.0, "Use a point in the Netherlands"),
])
async def test_outside_the_netherlands_is_outside_coverage(
    fakes: Target, tool: str, lat: float, lon: float, fix: str
) -> None:
    result = await _call(fakes, tool, {**HAPPY_CALLS[tool], "lat": lat, "lon": lon})
    body = error_body(result)
    assert body["error"] == "outside_coverage"
    assert fix in body["fix"]
    assert fakes.frost is None or not fakes.frost.requests  # refused before any upstream query


# -- Identity --------------------------------------------------------------------------


async def test_server_version_is_server_json_version(mcp_target: Target) -> None:
    async with mcp_target.client(mode="legacy") as client:  # legacy always carries serverInfo
        info = client.server_info
    assert info is not None
    assert info.version == json.loads(SERVER_JSON.read_text(encoding="utf-8"))["version"]


async def test_server_json_fits_the_registry() -> None:
    """The MCP registry refuses a description over 100 characters (schema 2025-12-11)."""
    data = json.loads(SERVER_JSON.read_text(encoding="utf-8"))
    assert len(data["description"]) <= 100
    assert re.fullmatch(r"\d+\.\d+\.\d+", data["version"])


async def test_server_json_counts_match_the_server(mcp_target: Target) -> None:
    description = json.loads(SERVER_JSON.read_text(encoding="utf-8"))["description"]
    async with mcp_target.client() as client:
        tools = (await client.list_tools()).tools
    counts = {m.group(2): int(m.group(1)) for m in re.finditer(r"(\d+) (tools|parameters)", description)}
    assert counts.get("tools", len(tools)) == len(tools)
    assert counts.get("parameters", len(CanonicalDatastream)) == len(CanonicalDatastream)
