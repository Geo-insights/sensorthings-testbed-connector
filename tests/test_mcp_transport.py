"""What a client sees before it calls a tool: the login challenge, the metadata, the Origins.

#52 review (2026-12-07): /mcp keeps serving anonymous callers and publishes no OAuth
metadata; /mcp/premium always needs a login, and its 401 carries a WWW-Authenticate
header pointing at its protected resource metadata, which is how claude.ai starts OAuth.
Browser clients from claude.ai or a local MCP Inspector must still pass the Origin check.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from starlette.testclient import TestClient

from mcp_server.auth import FAIL_INVALID, SCOPE_FREE, AuthContext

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
GOOD = {"Authorization": "Bearer good"}
OAUTH = {"Authorization": "Bearer oauth"}


class _StubAuthenticator:
    """'Bearer good' and 'Bearer oauth' are our OAuth tokens (two users); anything else is invalid."""

    async def authenticate(self, headers):  # type: ignore[no-untyped-def]
        value = headers.get("authorization", "")
        if not value:
            return AuthContext()
        if value == "Bearer good":
            return AuthContext(authenticated=True, user_id="u1", scopes=frozenset({SCOPE_FREE}),
                               auth_method="oauth", failure=None)
        if value == "Bearer oauth":
            return AuthContext(authenticated=True, user_id="u2", role="anon", client_id="c1",
                               scopes=frozenset({SCOPE_FREE}), auth_method="oauth", failure=None)
        return AuthContext(failure=FAIL_INVALID)


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    """One app per module: the SDK's session manager can start only once per app."""
    from mcp_server import server

    mp = pytest.MonkeyPatch()
    mp.setattr(server, "_get_authenticator", lambda: _StubAuthenticator())
    try:
        with TestClient(server.build_app(), base_url="https://mcp.geo-insights.nl") as c:
            yield c
    finally:
        mp.undo()


def test_oauth_metadata_is_advertised_for_the_premium_endpoint_only(client: TestClient) -> None:
    resp = client.get("/.well-known/oauth-protected-resource/mcp/premium")
    assert resp.status_code == 200
    body = resp.json()
    assert body["resource"] == "https://mcp.geo-insights.nl/mcp/premium"
    assert body["authorization_servers"] == ["https://mcp.geo-insights.nl/"]  # this server (#54)
    assert client.get("/.well-known/oauth-protected-resource").status_code == 404
    assert client.get("/.well-known/oauth-protected-resource/mcp").status_code == 404


def test_initialize_without_a_login_is_served_on_mcp(client: TestClient) -> None:
    resp = client.post("/mcp", json=INIT, headers=HEADERS)
    assert resp.status_code == 200
    assert "www-authenticate" not in resp.headers


def test_initialize_without_a_login_on_premium_is_401_with_the_metadata_url(client: TestClient) -> None:
    resp = client.post("/mcp/premium", json=INIT, headers=HEADERS)
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"] == (
        'Bearer resource_metadata="https://mcp.geo-insights.nl/.well-known/oauth-protected-resource/mcp/premium", '
        'scope="mcp:tools:free"'
    )


@pytest.mark.parametrize("path", ["/mcp", "/mcp/premium"])
def test_initialize_with_a_bad_token_says_invalid_token(client: TestClient, path: str) -> None:
    resp = client.post(path, json=INIT, headers={**HEADERS, "Authorization": "Bearer bad"})
    assert resp.status_code == 401
    assert 'error="invalid_token"' in resp.headers["www-authenticate"]
    assert ("resource_metadata" in resp.headers["www-authenticate"]) is (path == "/mcp/premium")


def test_premium_endpoint_serves_the_same_mcp_server(client: TestClient) -> None:
    resp = client.post("/mcp/premium", json=INIT, headers={**HEADERS, **OAUTH})
    assert resp.status_code == 200
    assert "Geo-Insights" in resp.text


def test_initialize_with_a_login_and_no_origin_is_served(client: TestClient) -> None:
    """claude.ai connectors call server-side: a token, no Origin."""
    resp = client.post("/mcp", json=INIT, headers={**HEADERS, **GOOD})
    assert resp.status_code == 200


@pytest.mark.parametrize(
    "origin",
    ["https://claude.ai", "https://claude.com", "http://localhost:6274", "http://127.0.0.1:6274"],
)
def test_expected_browser_origins_are_allowed(client: TestClient, origin: str) -> None:
    resp = client.post("/mcp", json=INIT, headers={**HEADERS, **GOOD, "Origin": origin})
    assert resp.status_code == 200


@pytest.mark.parametrize("origin", ["https://evil.example", "https://claude.ai.evil.example"])
def test_other_origins_are_still_refused(client: TestClient, origin: str) -> None:
    resp = client.post("/mcp", json=INIT, headers={**HEADERS, **GOOD, "Origin": origin})
    assert resp.status_code == 403


def test_health_and_metadata_need_no_login(client: TestClient) -> None:
    assert client.get("/health").status_code == 200
    assert client.get("/.well-known/oauth-protected-resource/mcp/premium").status_code == 200
