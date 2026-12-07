"""MCP protocol behaviour over Streamable HTTP, with the official client and with raw JSON-RPC.

protects: version negotiation, ping, JSON-RPC error codes, tool errors as isError results
fails_when: a protocol error where a tool error belongs, a 500 on bad input, wrong error code
no_claim: behaviour behind Caddy (the staging run covers that)
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from conftest import Target, error_body

pytestmark = pytest.mark.asyncio

ACCEPT = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


def _init(version: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": version, "capabilities": {},
                   "clientInfo": {"name": "contract-test", "version": "0"}},
    }


def _messages(resp: httpx.Response) -> list[dict[str, Any]]:
    """JSON-RPC messages from a JSON or an SSE response."""
    if resp.headers.get("content-type", "").startswith("text/event-stream"):
        return [json.loads(line[5:]) for line in resp.text.splitlines() if line.startswith("data:") and line[5:].strip()]
    return [resp.json()] if resp.content else []


async def _raw(target: Target, payload: dict[str, Any], *, session: str | None = None,
               version: str | None = None) -> httpx.Response:
    headers = {**ACCEPT, **target.headers}
    if session:
        headers["Mcp-Session-Id"] = session
    if version:
        headers["MCP-Protocol-Version"] = version
    async with httpx.AsyncClient(timeout=30) as http:
        return await http.post(target.url, json=payload, headers=headers)


async def _session(target: Target, version: str = "2025-06-18") -> tuple[str | None, str]:
    resp = await _raw(target, _init(version))
    assert resp.status_code == 200, resp.text
    result = _messages(resp)[0]["result"]
    sid = resp.headers.get("mcp-session-id")
    await _raw(target, {"jsonrpc": "2.0", "method": "notifications/initialized"}, session=sid,
               version=result["protocolVersion"])
    return sid, result["protocolVersion"]


async def test_initialize_reports_server_identity(mcp_target: Target) -> None:
    async with mcp_target.client(mode="legacy") as client:
        info = client.server_info
        assert info is not None
        assert info.name == "Geo-Insights Environmental Data"
        assert client.server_capabilities.tools is not None
        assert client.server_capabilities.resources is not None


async def test_auto_negotiation_connects(mcp_target: Target) -> None:
    async with mcp_target.client() as client:
        assert client.protocol_version


@pytest.mark.parametrize("asked", ["2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25", "1999-01-01"])
async def test_version_negotiation_answers_a_supported_version(mcp_target: Target, asked: str) -> None:
    """Older, current and unknown versions all get a valid version back, never an error."""
    resp = await _raw(mcp_target, _init(asked))
    assert resp.status_code == 200
    version = _messages(resp)[0]["result"]["protocolVersion"]
    assert isinstance(version, str) and len(version) == 10


async def test_ping_on_the_legacy_handshake(mcp_target: Target) -> None:
    """ping exists up to 2025-11-25 (2026-07-28 removed it); older clients still send it."""
    async with mcp_target.client(mode="legacy") as client:
        await client.send_ping()


async def test_unknown_method_is_32601(mcp_target: Target) -> None:
    sid, version = await _session(mcp_target)
    resp = await _raw(mcp_target, {"jsonrpc": "2.0", "id": 7, "method": "no/such/method"},
                      session=sid, version=version)
    msgs = _messages(resp)
    assert msgs and msgs[0]["error"]["code"] == -32601


async def test_unknown_session_is_404(mcp_target: Target) -> None:
    """A client whose session is gone (restart, expiry) must be told to initialize again."""
    resp = await _raw(mcp_target, {"jsonrpc": "2.0", "id": 8, "method": "tools/list"},
                      session="0" * 32, version="2025-06-18")
    if resp.status_code == 200:
        pytest.skip("stateless server: there are no sessions to lose")
    assert resp.status_code == 404


async def test_tool_error_is_an_isError_result(mcp_target: Target) -> None:
    """A tool failure reaches the model as a readable result, not as a protocol error."""
    async with mcp_target.client() as client:
        result = await client.call_tool("get_latest_readings", {"lat": 999, "lon": 4.47})
    assert error_body(result)["error"] == "invalid_coordinates"


async def test_missing_required_argument_is_not_a_crash(mcp_target: Target) -> None:
    async with mcp_target.client() as client:
        result = await client.call_tool("get_latest_readings", {"lat": 51.9})
    assert result.is_error
    assert "lon" in result.content[0].text  # type: ignore[union-attr]


async def test_wrong_argument_type_is_refused(mcp_target: Target) -> None:
    async with mcp_target.client() as client:
        result = await client.call_tool("get_latest_readings", {"lat": "north", "lon": 4.47})
    assert result.is_error


async def test_unknown_tool_is_reported(mcp_target: Target) -> None:
    async with mcp_target.client() as client:
        try:
            result = await client.call_tool("no_such_tool", {})
        except Exception as exc:  # a protocol error is acceptable for an unknown tool
            assert "no_such_tool" in str(exc) or "Unknown" in str(exc)
        else:
            assert result.is_error
