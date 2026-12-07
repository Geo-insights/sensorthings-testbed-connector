"""What a client sees before it calls a tool: the login challenge, the metadata, the Origins.

Decision 1 of the release checklist (2026-12-07): /mcp requires a login. Until then it
served anonymous callers and published no OAuth metadata (4a4c2a5), because Supabase's
OAuth server was off. Now a request without a login gets 401 with a WWW-Authenticate
header pointing at the protected resource metadata, which is how claude.ai starts OAuth.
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


class _StubAuthenticator:
    """'Bearer good' is a free account; anything else presented is invalid."""

    async def authenticate(self, headers):  # type: ignore[no-untyped-def]
        value = headers.get("authorization", "")
        if not value:
            return AuthContext()
        if value == "Bearer good":
            return AuthContext(authenticated=True, user_id="u1", scopes=frozenset({SCOPE_FREE}),
                               auth_method="jwt", failure=None)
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


@pytest.mark.parametrize(
    "path",
    ["/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"],
)
def test_oauth_metadata_is_advertised(client: TestClient, path: str) -> None:
    resp = client.get(path)
    assert resp.status_code == 200
    body = resp.json()
    assert body["resource"] == "https://mcp.geo-insights.nl/mcp"
    assert body["authorization_servers"] == ["https://upjxsqjnrnamsexrlkqx.supabase.co/auth/v1"]


def test_initialize_without_a_login_is_401_with_the_metadata_url(client: TestClient) -> None:
    resp = client.post("/mcp", json=INIT, headers=HEADERS)
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"] == (
        'Bearer resource_metadata="https://mcp.geo-insights.nl/.well-known/oauth-protected-resource/mcp", '
        'scope="mcp:tools:free"'
    )


def test_initialize_with_a_bad_token_says_invalid_token(client: TestClient) -> None:
    resp = client.post("/mcp", json=INIT, headers={**HEADERS, "Authorization": "Bearer bad"})
    assert resp.status_code == 401
    assert 'error="invalid_token"' in resp.headers["www-authenticate"]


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
    assert client.get("/.well-known/oauth-protected-resource/mcp").status_code == 200
