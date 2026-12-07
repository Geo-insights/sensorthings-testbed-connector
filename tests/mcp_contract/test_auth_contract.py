"""Login and tiers, end to end over HTTP (decisions 1 and 3 of the release checklist).

protects: 401 + WWW-Authenticate for a missing or bad login, the protected resource
          metadata at both well-known paths, token checks (signature, exp, iss, aud, kid,
          alg), API keys, free vs premium tools, no token passthrough to upstreams
fails_when: an anonymous or forged caller reaches a tool, a free account reaches a
            premium tool, a premium caller is refused, a client token leaks upstream
no_claim: Supabase's own OAuth server (authorize/token/registration), which is
          configured in Supabase, not here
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


async def _post(target: Target, headers: dict[str, str]) -> httpx.Response:
    async with httpx.AsyncClient(timeout=30) as http:
        return await http.post(target.url, json=INIT, headers={**ACCEPT, **headers})


def _base(target: Target) -> str:
    return target.url.rsplit("/mcp", 1)[0]


# -- 401 and the metadata it points at -----------------------------------------------


async def test_no_login_is_401_pointing_at_the_metadata(mcp_target: Target) -> None:
    from mcp_server.config import settings

    resp = await _post(mcp_target, {})
    assert resp.status_code == 401
    challenge = resp.headers["www-authenticate"]
    assert challenge.startswith("Bearer ")
    assert f'resource_metadata="{settings.resource_metadata_url}"' in challenge
    assert "error=" not in challenge  # nothing was presented, so nothing was invalid
    assert resp.json()["error"] == "unauthorized"


@pytest.mark.parametrize("path", ["/.well-known/oauth-protected-resource",
                                  "/.well-known/oauth-protected-resource/mcp"])
async def test_protected_resource_metadata(mcp_target: Target, path: str) -> None:
    from mcp_server.config import settings

    async with httpx.AsyncClient() as http:
        resp = await http.get(_base(mcp_target) + path)
    assert resp.status_code == 200
    meta = resp.json()
    assert meta["resource"] == settings.resource_url
    assert meta["resource"].endswith("/mcp")
    assert meta["authorization_servers"] == [settings.oauth_issuer]
    assert meta["authorization_servers"][0].endswith("/auth/v1")
    assert set(meta["scopes_supported"]) == {"mcp:tools:free", "mcp:tools:premium"}
    assert meta["bearer_methods_supported"] == ["header"]


def _forged(**overrides: Any) -> str:
    return mcp_fakes.issue_token(**overrides)


@pytest.mark.parametrize("token", [
    pytest.param(lambda: _forged(exp_delta=-3600), id="expired"),
    pytest.param(lambda: _forged(audience="someone-else"), id="wrong-audience"),
    pytest.param(lambda: _forged(issuer="https://evil.example/auth/v1"), id="wrong-issuer"),
    pytest.param(lambda: _forged(kid="unknown-kid"), id="unknown-kid"),
    pytest.param(lambda: jwt.encode({"sub": "x", "aud": "authenticated", "iss": mcp_fakes.ISSUER,
                                     "exp": 9_999_999_999}, "a-guessed-secret-of-at-least-32-bytes", algorithm="HS256"), id="hs256-no-secret"),
    pytest.param(lambda: jwt.encode({"sub": "x", "aud": "authenticated", "iss": mcp_fakes.ISSUER,
                                     "exp": 9_999_999_999}, None, algorithm="none"), id="alg-none"),
    pytest.param(lambda: _forged()[:-8] + "AAAAAAAA", id="bad-signature"),
    pytest.param(lambda: "not-a-jwt", id="garbage"),
])
async def test_bad_tokens_are_401_invalid_token(mcp_target: Target, token: Any) -> None:
    resp = await _post(mcp_target, {"Authorization": f"Bearer {token()}"})
    assert resp.status_code == 401
    assert 'error="invalid_token"' in resp.headers["www-authenticate"]


@pytest.mark.parametrize("headers", [
    {"Authorization": "Basic dXNlcjpwYXNz"},
    {"Authorization": "Bearer"},
    {"X-API-Key": "gi_nothex_tooshort"},
    {"X-API-Key": "gi_0000cccc_" + "u" * 32},  # well-formed, unknown
])
async def test_other_bad_credentials_are_401(mcp_target: Target, headers: dict[str, str]) -> None:
    resp = await _post(mcp_target, headers)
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
