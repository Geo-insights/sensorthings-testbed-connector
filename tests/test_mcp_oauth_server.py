"""The MCP server's own OAuth 2.1 authorization server (#54, part of #50).

protects: registration rules (redirect URIs, rate limit per IP, client cap, names), the
          authorize -> consent -> token flow with PKCE, the consent endpoints (session
          token required, a request decided once), tokens stored as hashes only, code and
          refresh token replay revoking the grant, rotation, /revoke ending the grant,
          resource indicators, premium read from the account per request (not the token),
          a deleted account losing its tokens, purge
fails_when: a client registers a javascript:/http redirect, a code or refresh token works
            twice, a token survives revocation, someone without a Supabase session
            completes consent, a client-requested scope grants premium, a token is
            readable from the database file
no_claim: the consent page's browser code (test_mcp_consent_page.py), claude.ai and other
          real clients (manual check on staging, see docs/designs/mcp-oauth-server.md)
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import sqlite3
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from mcp_server.auth import FAIL_UNAVAILABLE, INVALID, SCOPE_FREE, SCOPE_PREMIUM, AuthContext
from mcp_server.oauth_server import (
    ACCESS_PREFIX,
    PENDING_TTL,
    REFRESH_PREFIX,
    GeoInsightsOAuthProvider,
    OAuthTokenVerifier,
    UserScopeLookup,
    oauth_routes,
    redirect_matches,
    redirect_uri_problem,
)
from mcp_server.oauth_store import OAuthStore

ISSUER = "https://mcp.test"
PREMIUM = f"{ISSUER}/mcp/premium"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
USER = "11111111-2222-4333-8444-555555555555"
FREE_USER = "11111111-2222-4333-8444-666666666666"
GONE = "11111111-2222-4333-8444-777777777777"


class Clock:
    def __init__(self) -> None:
        self.now = time.time()  # the SDK checks code expiry against the real time

    def __call__(self) -> float:
        return self.now


class Sessions:
    """Stands in for JwtVerifier on the consent decision."""

    async def verify(self, token: str) -> AuthContext:
        if token == "session-ok":
            return AuthContext(authenticated=True, user_id=USER, auth_method="session", failure=None)
        if token == "session-down":
            return AuthContext(failure=FAIL_UNAVAILABLE)
        if token == "dev-token":
            return AuthContext(authenticated=True, user_id=USER, auth_method="dev", failure=None)
        return INVALID


def _admin_api(request: httpx.Request) -> httpx.Response:
    user_id = request.url.path.rsplit("/", 1)[-1]
    assert request.headers["authorization"] == "Bearer service-key"
    if user_id == USER:
        return httpx.Response(200, json={"app_metadata": {"mcp_scopes": [SCOPE_FREE, SCOPE_PREMIUM, "admin"]}})
    if user_id == FREE_USER:
        return httpx.Response(200, json={"app_metadata": {}})
    if user_id == GONE:
        return httpx.Response(404, json={"msg": "User not found"})
    return httpx.Response(500)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(tmp_path: Any, clock: Clock) -> OAuthStore:
    return OAuthStore(str(tmp_path / "data" / "oauth.sqlite3"), clock=clock)


@pytest.fixture
def provider(store: OAuthStore) -> GeoInsightsOAuthProvider:
    return GeoInsightsOAuthProvider(store, issuer=ISSUER, resources={PREMIUM, f"{ISSUER}/mcp"})


@pytest.fixture
def client(provider: GeoInsightsOAuthProvider) -> TestClient:
    app = Starlette(routes=oauth_routes(provider))
    app.state.oauth_provider = provider
    app.state.session_verifier = Sessions()
    return TestClient(app, base_url=ISSUER)


def _verifier(provider: GeoInsightsOAuthProvider, handler: Any = _admin_api) -> OAuthTokenVerifier:
    return OAuthTokenVerifier(provider, UserScopeLookup("https://sb.test", "service-key",
                                                        transport=httpx.MockTransport(handler)))


def _register(client: TestClient, **extra: Any) -> dict[str, Any]:
    body = {"redirect_uris": [CALLBACK], "client_name": "Claude", "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"], **extra}
    resp = client.post("/register", json=body)
    assert resp.status_code == 201, resp.text
    return dict(resp.json())


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _authorize(client: TestClient, client_id: str, challenge: str, **extra: str) -> str:
    """/authorize -> the request id the consent page gets."""
    params = {"response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK, "state": "st-1",
              "code_challenge": challenge, "code_challenge_method": "S256", "resource": PREMIUM, **extra}
    resp = client.get("/authorize", params=params, follow_redirects=False)
    assert resp.status_code == 302, resp.text
    location = urlparse(resp.headers["location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == f"{ISSUER}/oauth/consent"
    return parse_qs(location.query)["request"][0]


def _decide(client: TestClient, request_id: str, decision: str = "allow", token: str = "session-ok") -> httpx.Response:
    return client.post("/oauth/consent/decision", json={"request": request_id, "decision": decision},
                       headers={"Authorization": f"Bearer {token}"})


def _code_from(resp: httpx.Response) -> str:
    query = parse_qs(urlparse(resp.json()["redirect"]).query)
    assert query["state"] == ["st-1"]
    return query["code"][0]


def _token(client: TestClient, client_id: str, code: str, verifier: str) -> httpx.Response:
    return client.post("/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": CALLBACK,
                                       "client_id": client_id, "code_verifier": verifier, "resource": PREMIUM})


def _login(client: TestClient) -> tuple[str, dict[str, Any]]:
    """The whole flow: register, authorize, allow, token. Returns (client_id, tokens)."""
    client_id = _register(client)["client_id"]
    verifier, challenge = _pkce()
    code = _code_from(_decide(client, _authorize(client, client_id, challenge)))
    resp = _token(client, client_id, code, verifier)
    assert resp.status_code == 200, resp.text
    return client_id, dict(resp.json())


def _refresh(client: TestClient, client_id: str, refresh_token: str) -> httpx.Response:
    return client.post("/token", data={"grant_type": "refresh_token", "refresh_token": refresh_token,
                                       "client_id": client_id})


# -- Metadata and registration ------------------------------------------------------------


def test_metadata_names_this_server_and_s256(client: TestClient) -> None:
    meta = client.get("/.well-known/oauth-authorization-server").json()
    assert meta["issuer"] == f"{ISSUER}/"
    assert meta["authorization_endpoint"] == f"{ISSUER}/authorize"
    assert meta["token_endpoint"] == f"{ISSUER}/token"
    assert meta["registration_endpoint"] == f"{ISSUER}/register"
    assert meta["revocation_endpoint"] == f"{ISSUER}/revoke"
    assert meta["code_challenge_methods_supported"] == ["S256"]


@pytest.mark.parametrize("uri", [
    "https://claude.ai/api/mcp/auth_callback", "http://127.0.0.1:33418/callback", "http://localhost/cb",
    "http://[::1]:9000/cb", "cursor://anysphere.cursor-retrieval/oauth/callback", "vscode://vscode.github-auth/cb",
])
def test_allowed_redirect_uris(uri: str) -> None:
    assert redirect_uri_problem(uri) is None


@pytest.mark.parametrize("uri", [
    "javascript:alert(1)", "data:text/html,x", "vbscript:x", "file:///etc/passwd", "http://evil.example/cb",
    "https://claude.ai/cb#frag", "ws://127.0.0.1/cb", "noscheme/cb", "https:///nohost",
])
def test_refused_redirect_uris(uri: str) -> None:
    assert redirect_uri_problem(uri) is not None


def test_loopback_redirects_match_on_any_port_and_nothing_else_does() -> None:
    assert redirect_matches("http://127.0.0.1/callback", "http://127.0.0.1:51234/callback")
    assert not redirect_matches("http://127.0.0.1/callback", "http://127.0.0.1:51234/other")
    assert not redirect_matches("http://127.0.0.1/callback", "http://localhost:51234/callback")
    assert not redirect_matches("https://claude.ai/cb", "https://claude.ai:8443/cb")


@pytest.mark.parametrize("uris", [[], ["javascript:alert(1)"], ["http://evil.example/cb"],
                                  [f"https://a.example/{i}" for i in range(11)]])
def test_registration_refuses_bad_redirect_uris(client: TestClient, uris: list[str]) -> None:
    resp = client.post("/register", json={"redirect_uris": uris, "token_endpoint_auth_method": "none"})
    assert resp.status_code == 400


def test_registration_cleans_the_client_name(client: TestClient, provider: GeoInsightsOAuthProvider) -> None:
    info = _register(client, client_name="Cla\u0000ude‮" + "x" * 300)
    assert info["client_name"].startswith("Claude")
    stored = provider.store.get_client(info["client_id"])
    assert stored is not None and "\\u0000" not in stored and len(info["client_name"]) <= 100


def test_registration_is_limited_per_ip(client: TestClient) -> None:
    for _ in range(10):
        _register(client)
    resp = client.post("/register", json={"redirect_uris": [CALLBACK], "token_endpoint_auth_method": "none"})
    assert resp.status_code == 429 and resp.headers["retry-after"] == "3600"


def test_registration_closes_at_the_client_cap(store: OAuthStore) -> None:
    provider = GeoInsightsOAuthProvider(store, issuer=ISSUER, resources={PREMIUM}, max_clients=1)
    app = Starlette(routes=oauth_routes(provider))
    client = TestClient(app, base_url=ISSUER)
    _register(client)
    assert client.post("/register", json={"redirect_uris": [CALLBACK]}).status_code == 400


# -- The flow --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_full_flow_gives_tokens_only_this_server_knows(client: TestClient,
                                                                 provider: GeoInsightsOAuthProvider) -> None:
    client_id, tokens = _login(client)
    assert tokens["access_token"].startswith(ACCESS_PREFIX)
    assert tokens["refresh_token"].startswith(REFRESH_PREFIX)
    assert tokens["token_type"].lower() == "bearer" and tokens["expires_in"] == 3600
    ctx = await _verifier(provider).verify(tokens["access_token"])
    assert ctx.authenticated and ctx.auth_method == "oauth" and ctx.user_id == USER
    assert ctx.client_id == client_id
    assert ctx.scopes == frozenset({SCOPE_FREE, SCOPE_PREMIUM})  # "admin" from app_metadata dropped


def test_the_database_keeps_hashes_not_tokens(client: TestClient, store: OAuthStore) -> None:
    _, tokens = _login(client)
    with sqlite3.connect(store.path) as db:
        dump = "\n".join(db.iterdump())
    assert tokens["access_token"] not in dump and tokens["refresh_token"] not in dump
    assert hashlib.sha256(tokens["access_token"].encode()).hexdigest() in dump


def test_the_consent_page_sees_who_asks_and_where_the_user_goes(client: TestClient) -> None:
    client_id = _register(client)["client_id"]
    request_id = _authorize(client, client_id, _pkce()[1])
    resp = client.get("/oauth/consent/request", params={"id": request_id})
    assert resp.status_code == 200 and resp.headers["cache-control"] == "no-store"
    details = resp.json()
    assert details["client_name"] == "Claude" and details["verified"] is False
    assert details["redirect_host"] == "claude.ai" and details["redirect_uri"] == CALLBACK


@pytest.mark.parametrize("request_id", ["", "short", "x" * 40, "../../etc/passwd" + "a" * 30])
def test_unknown_requests_are_400(client: TestClient, request_id: str) -> None:
    assert client.get("/oauth/consent/request", params={"id": request_id}).status_code == 400
    assert _decide(client, request_id).status_code == 400


def test_deny_sends_access_denied_back(client: TestClient) -> None:
    client_id = _register(client)["client_id"]
    resp = _decide(client, _authorize(client, client_id, _pkce()[1]), decision="deny")
    query = parse_qs(urlparse(resp.json()["redirect"]).query)
    assert query["error"] == ["access_denied"] and query["state"] == ["st-1"] and "code" not in query


@pytest.mark.parametrize("token,status", [(None, 401), ("forged", 401), ("dev-token", 401), ("session-down", 503)])
def test_only_a_supabase_session_decides(client: TestClient, token: str | None, status: int) -> None:
    client_id = _register(client)["client_id"]
    request_id = _authorize(client, client_id, _pkce()[1])
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    resp = client.post("/oauth/consent/decision", json={"request": request_id, "decision": "allow"}, headers=headers)
    assert resp.status_code == status
    assert _decide(client, request_id).status_code == 200  # the request was not used up


@pytest.mark.parametrize("body", [None, [], {"request": "ID"}, {"decision": "allow"},
                                  {"request": "ID", "decision": "maybe"}, {"request": ["ID"], "decision": "allow"}])
def test_a_malformed_decision_is_400(client: TestClient, body: Any) -> None:
    client_id = _register(client)["client_id"]
    request_id = _authorize(client, client_id, _pkce()[1])
    payload = body
    if isinstance(body, dict):
        payload = {k: (request_id if v == "ID" else [request_id] if v == ["ID"] else v) for k, v in body.items()}
    resp = client.post("/oauth/consent/decision", json=payload, headers={"Authorization": "Bearer session-ok"})
    assert resp.status_code == 400
    assert _decide(client, request_id).status_code == 200  # still pending


def test_a_request_is_decided_once_and_expires(client: TestClient, clock: Clock) -> None:
    client_id = _register(client)["client_id"]
    request_id = _authorize(client, client_id, _pkce()[1])
    assert _decide(client, request_id).status_code == 200
    assert _decide(client, request_id).status_code == 400
    late = _authorize(client, client_id, _pkce()[1])
    clock.now += PENDING_TTL + 1
    assert client.get("/oauth/consent/request", params={"id": late}).status_code == 400
    assert _decide(client, late).status_code == 400


def test_a_resource_other_than_ours_is_refused(client: TestClient) -> None:
    client_id = _register(client)["client_id"]
    params = {"response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK, "state": "s",
              "code_challenge": _pkce()[1], "code_challenge_method": "S256", "resource": "https://evil.example/api"}
    resp = client.get("/authorize", params=params, follow_redirects=False)
    assert resp.status_code == 302 and "error=invalid_target" in resp.headers["location"]


def test_an_unregistered_redirect_uri_is_refused_without_redirecting(client: TestClient) -> None:
    client_id = _register(client)["client_id"]
    params = {"response_type": "code", "client_id": client_id, "redirect_uri": "https://evil.example/cb",
              "code_challenge": _pkce()[1], "code_challenge_method": "S256"}
    resp = client.get("/authorize", params=params, follow_redirects=False)
    assert resp.status_code == 400


def test_a_wrong_pkce_verifier_gets_no_token(client: TestClient) -> None:
    client_id = _register(client)["client_id"]
    _, challenge = _pkce()
    code = _code_from(_decide(client, _authorize(client, client_id, challenge)))
    resp = _token(client, client_id, code, secrets.token_urlsafe(48))
    assert resp.status_code == 400 and resp.json()["error"] == "invalid_grant"


@pytest.mark.asyncio
async def test_a_code_used_twice_revokes_the_grant(client: TestClient, provider: GeoInsightsOAuthProvider) -> None:
    client_id = _register(client)["client_id"]
    verifier, challenge = _pkce()
    code = _code_from(_decide(client, _authorize(client, client_id, challenge)))
    first = _token(client, client_id, code, verifier)
    assert first.status_code == 200
    assert _token(client, client_id, code, verifier).status_code == 400
    assert await _verifier(provider).verify(first.json()["access_token"]) == INVALID
    assert _refresh(client, client_id, first.json()["refresh_token"]).status_code == 400


def test_a_code_is_bound_to_its_client(client: TestClient) -> None:
    client_id = _register(client)["client_id"]
    other = _register(client)["client_id"]
    verifier, challenge = _pkce()
    code = _code_from(_decide(client, _authorize(client, client_id, challenge)))
    assert _token(client, other, code, verifier).status_code == 400


@pytest.mark.asyncio
async def test_refresh_rotates_and_a_replay_revokes_the_grant(client: TestClient,
                                                              provider: GeoInsightsOAuthProvider) -> None:
    client_id, tokens = _login(client)
    second = _refresh(client, client_id, tokens["refresh_token"])
    assert second.status_code == 200, second.text
    new = second.json()
    assert new["refresh_token"] != tokens["refresh_token"]
    assert (await _verifier(provider).verify(new["access_token"])).authenticated
    # The old refresh token again: someone else holds it too. Everything of the grant ends.
    assert _refresh(client, client_id, tokens["refresh_token"]).status_code == 400
    assert await _verifier(provider).verify(new["access_token"]) == INVALID
    assert _refresh(client, client_id, new["refresh_token"]).status_code == 400


@pytest.mark.asyncio
async def test_revoke_ends_the_grant(client: TestClient, provider: GeoInsightsOAuthProvider) -> None:
    client_id, tokens = _login(client)
    # mcp SDK 2.3.0 requires the client_secret field even for public clients (empty is fine).
    resp = client.post("/revoke", data={"token": tokens["access_token"], "client_id": client_id, "client_secret": ""})
    assert resp.status_code == 200
    assert await _verifier(provider).verify(tokens["access_token"]) == INVALID
    assert _refresh(client, client_id, tokens["refresh_token"]).status_code == 400


@pytest.mark.asyncio
async def test_an_access_token_expires(client: TestClient, provider: GeoInsightsOAuthProvider, clock: Clock) -> None:
    _, tokens = _login(client)
    clock.now += 3601
    assert await _verifier(provider).verify(tokens["access_token"]) == INVALID


# -- Premium per request -------------------------------------------------------------------


async def _token_for(provider: GeoInsightsOAuthProvider, subject: str, scopes: list[str]) -> str:
    provider.store.add_grant("g-" + subject[-4:], "c", subject)
    return provider._issue("c", "g-" + subject[-4:], subject, scopes, PREMIUM).access_token


@pytest.mark.asyncio
async def test_premium_comes_from_the_account_not_the_requested_scope(provider: GeoInsightsOAuthProvider) -> None:
    token = await _token_for(provider, FREE_USER, [SCOPE_FREE, SCOPE_PREMIUM])
    ctx = await _verifier(provider).verify(token)
    assert ctx.authenticated and ctx.scopes == frozenset({SCOPE_FREE}) and not ctx.entitlement_unknown


@pytest.mark.asyncio
async def test_lookup_down_keeps_free_tools_and_marks_premium_unknown(provider: GeoInsightsOAuthProvider) -> None:
    token = await _token_for(provider, USER, [SCOPE_FREE])

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    ctx = await _verifier(provider, down).verify(token)
    assert ctx.authenticated and ctx.scopes == frozenset({SCOPE_FREE}) and ctx.entitlement_unknown


@pytest.mark.asyncio
async def test_a_deleted_account_loses_its_grant(provider: GeoInsightsOAuthProvider) -> None:
    token = await _token_for(provider, GONE, [SCOPE_FREE])
    assert await _verifier(provider).verify(token) == INVALID
    assert await provider.load_access_token(token) is None


@pytest.mark.asyncio
async def test_lookups_are_cached_for_a_minute() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return _admin_api(request)

    now = [0.0]
    lookup = UserScopeLookup("https://sb.test", "service-key", transport=httpx.MockTransport(handler),
                             clock=lambda: now[0])
    assert await lookup.lookup(USER) == frozenset({SCOPE_FREE, SCOPE_PREMIUM})
    await lookup.lookup(USER)
    assert len(calls) == 1
    now[0] += 61
    await lookup.lookup(USER)
    assert len(calls) == 2
    assert await lookup.lookup("not-a-uuid/../../admin") is None and len(calls) == 2


# -- Housekeeping -------------------------------------------------------------------------


def test_purge_drops_what_expired_and_clients_nobody_uses(store: OAuthStore, clock: Clock) -> None:
    store.add_client("unused", "{}", "1.2.3.4")
    store.add_client("used", "{}", "1.2.3.4")
    store.touch_client("used")
    store.add_pending("r" * 43, "used", "{}", PENDING_TTL)
    store.add_grant("g", "used", USER)
    store.add_secret("refresh", "rt", "g", "{}", 100)
    clock.now += 8 * 86_400
    store.purge()
    assert store.get_client("unused") is None and store.get_client("used") is not None
    assert store.get_pending("r" * 43) is None and store.get_secret("refresh", "rt") is None
    clock.now += 91 * 86_400
    store.purge()
    assert store.count_clients() == 0


def test_building_the_store_touches_no_disk(tmp_path: Any) -> None:
    path = tmp_path / "nested" / "oauth.sqlite3"
    store = OAuthStore(str(path))
    assert not path.parent.exists()
    assert store.count_clients() == 0 and path.exists()
    store.close()
