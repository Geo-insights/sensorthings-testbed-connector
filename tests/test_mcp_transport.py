"""What a client sees before it calls a tool: no OAuth metadata, and which Origins pass.

Until 2026-12-01 the server published /.well-known/oauth-protected-resource pointing at
Supabase, whose OAuth server is off, with no registration endpoint and an issuer without
/auth/v1. Strict MCP clients would try that login flow and fail, while the server never
requires a token (anonymous = free tier). Browser clients from claude.ai or a local MCP
Inspector got 403 "Invalid Origin header".
"""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}
HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


@pytest.fixture(scope="module")
def client():  # type: ignore[no-untyped-def]
    """One client per module: the SDK's session manager can start only once per app."""
    from mcp_server import server

    with TestClient(server.app, base_url="https://mcp.geo-insights.nl") as c:
        yield c


@pytest.mark.parametrize(
    "path",
    ["/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"],
)
def test_no_oauth_metadata_is_advertised(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 404


def test_initialize_without_token_or_origin_is_served(client: TestClient) -> None:
    """claude.ai connectors call server-side: no token, no Origin. Must not get 401/403."""
    resp = client.post("/mcp", json=INIT, headers=HEADERS)
    assert resp.status_code == 200


@pytest.mark.parametrize(
    "origin",
    ["https://claude.ai", "https://claude.com", "http://localhost:6274", "http://127.0.0.1:6274"],
)
def test_expected_browser_origins_are_allowed(client: TestClient, origin: str) -> None:
    resp = client.post("/mcp", json=INIT, headers={**HEADERS, "Origin": origin})
    assert resp.status_code == 200


@pytest.mark.parametrize("origin", ["https://evil.example", "https://claude.ai.evil.example"])
def test_other_origins_are_still_refused(client: TestClient, origin: str) -> None:
    resp = client.post("/mcp", json=INIT, headers={**HEADERS, "Origin": origin})
    assert resp.status_code == 403
