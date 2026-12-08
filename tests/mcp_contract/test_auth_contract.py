"""Login and tiers, end to end over HTTP (#52 review decisions, 2026-12-07).

protects: /mcp serves anonymous callers (free tools) and refuses only credentials that
          are present and wrong (401, no metadata); the premium endpoint always needs a
          login (401 + WWW-Authenticate pointing at its metadata) and refuses session
          tokens; OAuth tokens shaped by the access token hook (aud = this server, role
          anon, client_id) work on both; token checks (signature, exp, iss, aud, kid,
          alg, role); API keys; free vs premium tools; premium_required points at the
          premium endpoint; mcp:tools:premium only from app_metadata; no token passthrough
fails_when: a forged caller reaches a tool, an anonymous caller gets a 401 on /mcp, a
            session token works on the premium endpoint, a client-requested scope or
            user_metadata grants premium, a client token leaks upstream
no_claim: Supabase's own OAuth server and its hook (authorize/token/registration, what a
          refreshed token carries): see tests/mcp_contract/test_oauth_hook_live.py
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import jwt
import mcp_fakes
import pytest
from conftest import Target, error_body

pytestmark = [pytest.mark.asyncio, pytest.mark.inprocess_only]

INIT = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {},
               "clientInfo": {"name": "contract-test", "version": "0"}},
}
ACCEPT = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


async def _post(target: Target, headers: dict[str, str], *, premium: bool = False) -> httpx.Response:
    url = _premium_url(target) if premium else target.url
    async with httpx.AsyncClient(timeout=30) as http:
        return await http.post(url, json=INIT, headers={**ACCEPT, **headers})


def _base(target: Target) -> str:
    return target.url.rsplit("/mcp", 1)[0]


def _premium_url(target: Target) -> str:
    from mcp_server.config import settings

    return _base(target) + settings.premium_path


ENDPOINTS = [pytest.param(False, id="mcp"), pytest.param(True, id="premium")]


# -- /mcp: anonymous allowed -----------------------------------------------------------


async def test_mcp_without_a_login_is_served(mcp_target: Target) -> None:
    resp = await _post(mcp_target, {})
    assert resp.status_code == 200
    async with mcp_target.client(headers={}) as client:
        result = await client.call_tool("get_parameters", {})
    assert not result.is_error


async def test_premium_required_on_mcp_points_at_the_premium_endpoint(mcp_target: Target) -> None:
    from mcp_server.config import settings

    async with mcp_target.client(headers={}) as client:
        result = await client.call_tool("rank_measures", {"gemeente_code": "GM0599"})
    body = error_body(result)
    assert body["error"] == "premium_required" and body["retryable"] is False
    assert body["login_url"] == settings.premium_url
    assert settings.premium_url in body["fix"]
    assert settings.premium_url.endswith("/mcp/premium")


async def test_mcp_publishes_no_protected_resource_metadata(mcp_target: Target) -> None:
    async with httpx.AsyncClient() as http:
        for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
            assert (await http.get(_base(mcp_target) + path)).status_code == 404, path


# -- The premium endpoint: login required ---------------------------------------------


async def test_premium_endpoint_without_a_login_is_401_pointing_at_its_metadata(mcp_target: Target) -> None:
    from mcp_server.config import settings

    resp = await _post(mcp_target, {}, premium=True)
    assert resp.status_code == 401
    challenge = resp.headers["www-authenticate"]
    assert challenge.startswith("Bearer ")
    assert f'resource_metadata="{settings.premium_metadata_url}"' in challenge
    assert settings.premium_metadata_url.endswith("/.well-known/oauth-protected-resource/mcp/premium")
    assert "error=" not in challenge  # nothing was presented, so nothing was invalid
    assert resp.json()["error"] == "unauthorized"


async def test_premium_protected_resource_metadata(mcp_target: Target) -> None:
    from mcp_server.config import settings

    async with httpx.AsyncClient() as http:
        resp = await http.get(_base(mcp_target) + settings.premium_metadata_path)
    assert resp.status_code == 200
    meta = resp.json()
    assert meta["resource"] == settings.premium_url
    assert meta["authorization_servers"] == [settings.oauth_issuer]
    assert meta["authorization_servers"][0].endswith("/auth/v1")
    assert set(meta["scopes_supported"]) == {"mcp:tools:free", "mcp:tools:premium"}
    assert meta["bearer_methods_supported"] == ["header"]


async def test_session_tokens_work_on_mcp_but_not_on_the_premium_endpoint(mcp_target: Target) -> None:
    session = {"Authorization": f"Bearer {mcp_fakes.issue_token('user-premium', premium=True)}"}
    assert (await _post(mcp_target, session)).status_code == 200
    resp = await _post(mcp_target, session, premium=True)
    assert resp.status_code == 401
    assert 'error="invalid_token"' in resp.headers["www-authenticate"]


async def test_oauth_tokens_work_on_both_endpoints(mcp_target: Target) -> None:
    oauth = {"Authorization": f"Bearer {mcp_fakes.issue_token('user-premium', premium=True, oauth=True)}"}
    assert (await _post(mcp_target, oauth)).status_code == 200
    assert (await _post(mcp_target, oauth, premium=True)).status_code == 200
    premium_target = Target(url=_premium_url(mcp_target))
    async with premium_target.client(headers=oauth) as client:
        result = await client.call_tool("rank_measures", {"gemeente_code": "GM0599"})
    assert not result.is_error


async def test_free_oauth_account_logs_in_on_the_premium_endpoint_but_stays_free(mcp_target: Target) -> None:
    oauth = {"Authorization": f"Bearer {mcp_fakes.issue_token('user-free', oauth=True)}"}
    async with Target(url=_premium_url(mcp_target)).client(headers=oauth) as client:
        free = await client.call_tool("get_parameters", {})
        ranked = await client.call_tool("rank_measures", {"gemeente_code": "GM0599"})
    assert not free.is_error
    assert error_body(ranked)["error"] == "premium_required"


@pytest.mark.parametrize("claims", [
    pytest.param({"scope": "openid mcp:tools:premium"}, id="scope-claim"),
    pytest.param({"scp": ["mcp:tools:premium"]}, id="scp-claim"),
    pytest.param({"user_metadata": {"mcp_scopes": ["mcp:tools:premium"]}}, id="user-metadata"),
])
async def test_premium_never_comes_from_a_requested_scope(mcp_target: Target, claims: dict[str, Any]) -> None:
    """mcp:tools:premium comes from app_metadata only (users and clients cannot write it)."""
    token = mcp_fakes.issue_token("user-free", oauth=True, **claims)
    async with Target(url=_premium_url(mcp_target)).client(headers={"Authorization": f"Bearer {token}"}) as client:
        result = await client.call_tool("rank_measures", {"gemeente_code": "GM0599"})
    assert error_body(result)["error"] == "premium_required"


def _forged(**overrides: Any) -> str:
    return mcp_fakes.issue_token(**overrides)


@pytest.mark.parametrize("premium", ENDPOINTS)
@pytest.mark.parametrize("token", [
    pytest.param(lambda: _forged(exp_delta=-3600), id="expired"),
    pytest.param(lambda: _forged(oauth=True, exp_delta=-3600), id="expired-oauth"),
    pytest.param(lambda: _forged(audience="someone-else"), id="wrong-audience"),
    pytest.param(lambda: _forged(issuer="https://evil.example/auth/v1"), id="wrong-issuer"),
    pytest.param(lambda: _forged(kid="unknown-kid"), id="unknown-kid"),
    # aud and role must belong together: what the hook makes, or an ordinary session.
    pytest.param(lambda: _forged(oauth=True, role="authenticated"), id="oauth-aud-role-authenticated"),
    pytest.param(lambda: _forged(audience=mcp_fakes.OAUTH_AUDIENCE, role="anon"), id="oauth-aud-no-client-id"),
    pytest.param(lambda: _forged(role="anon"), id="session-aud-role-anon"),
    pytest.param(lambda: _forged(role="service_role"), id="service-role"),
    pytest.param(lambda: jwt.encode({"sub": "x", "aud": "authenticated", "iss": mcp_fakes.ISSUER,
                                     "exp": 9_999_999_999}, "a-guessed-secret-of-at-least-32-bytes", algorithm="HS256"), id="hs256-no-secret"),
    pytest.param(lambda: jwt.encode({"sub": "x", "aud": "authenticated", "iss": mcp_fakes.ISSUER,
                                     "exp": 9_999_999_999}, None, algorithm="none"), id="alg-none"),
    pytest.param(lambda: _forged()[:-8] + "AAAAAAAA", id="bad-signature"),
    pytest.param(lambda: "not-a-jwt", id="garbage"),
])
async def test_bad_tokens_are_401_invalid_token(mcp_target: Target, token: Any, premium: bool) -> None:
    """On /mcp too: a client with an expired token must hear so, to refresh it."""
    from mcp_server.config import settings

    resp = await _post(mcp_target, {"Authorization": f"Bearer {token()}"}, premium=premium)
    assert resp.status_code == 401
    challenge = resp.headers["www-authenticate"]
    assert 'error="invalid_token"' in challenge
    assert (settings.premium_metadata_url in challenge) is premium


@pytest.mark.parametrize("premium", ENDPOINTS)
@pytest.mark.parametrize("headers", [
    {"Authorization": "Basic dXNlcjpwYXNz"},
    {"Authorization": "Bearer"},
    {"X-API-Key": "gi_nothex_tooshort"},
    {"X-API-Key": "gi_0000cccc_" + "u" * 32},  # well-formed, unknown
])
async def test_other_bad_credentials_are_401(mcp_target: Target, headers: dict[str, str], premium: bool) -> None:
    resp = await _post(mcp_target, headers, premium=premium)
    assert resp.status_code == 401


async def test_api_key_check_down_is_503_not_401(fakes: Target) -> None:
    assert fakes.supabase is not None
    fakes.supabase.fail = "connect"
    resp = await _post(fakes, {"X-API-Key": "gi_0000dddd_" + "d" * 32})
    assert resp.status_code == 503
    assert resp.headers["retry-after"] == "30"


# -- Tiers -----------------------------------------------------------------------------


async def test_free_account_reaches_free_tools(mcp_target: Target) -> None:
    async with mcp_target.client() as client:
        result = await client.call_tool("get_parameters", {})
    assert not result.is_error


@pytest.mark.parametrize("tool,args", [
    ("rank_measures", {"gemeente_code": "GM0599"}),
    ("get_policy_requirements", {"gemeente_code_or_name": "GM0599"}),
    ("get_readings_history", {"lat": 51.92, "lon": 4.47, "parameter": "pm25",
                              "start": "2026-12-01T00:00:00Z", "end": "2026-12-02T00:00:00Z"}),
])
async def test_free_account_is_refused_premium_tools(mcp_target: Target, tool: str, args: dict[str, Any]) -> None:
    async with mcp_target.client() as client:
        result = await client.call_tool(tool, args)
    body = error_body(result)
    assert body["error"] == "premium_required"
    assert body["retryable"] is False


async def test_premium_account_reaches_premium_tools(mcp_target: Target) -> None:
    async with mcp_target.client(headers=mcp_target.premium_headers) as client:
        result = await client.call_tool("rank_measures", {"gemeente_code": "GM0599"})
    assert not result.is_error


@pytest.mark.parametrize("key,premium", [(mcp_fakes.PRO_KEY, True), (mcp_fakes.FREE_KEY, False)])
async def test_api_keys_follow_the_org_plan(mcp_target: Target, key: str, premium: bool) -> None:
    async with mcp_target.client(headers={"X-API-Key": key}) as client:
        free = await client.call_tool("search_bgi_measures", {})
        ranked = await client.call_tool("rank_measures", {"gemeente_code": "GM0599"})
    assert not free.is_error
    assert ranked.is_error is (not premium)


async def test_client_credentials_never_reach_the_upstreams(fakes: Target) -> None:
    """No token passthrough: upstream calls carry the server's own credentials only."""
    token = fakes.premium_headers["Authorization"].split(" ", 1)[1]
    async with fakes.client(headers=fakes.premium_headers) as client:
        await client.call_tool("get_latest_readings", {"lat": 51.92, "lon": 4.47})
        await client.call_tool("rank_measures", {"gemeente_code": "GM0599"})
    assert fakes.frost is not None and fakes.supabase is not None
    seen = fakes.frost.requests + fakes.supabase.requests
    assert seen, "the calls should have reached the fakes"
    for request in seen:
        assert token not in json.dumps(dict(request.headers))
        assert token not in str(request.url)
