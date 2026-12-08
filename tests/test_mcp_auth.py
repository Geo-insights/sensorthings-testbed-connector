"""Tests for MCP server auth: access-token checks, scopes, the authenticator.

protects: JwtVerifier (JWKS keys, rotation, outage, HS256 legacy secret; exp, iss, aud,
          sub required), scope extraction, require_scope errors, Authenticator precedence,
          Supabase session tokens refused on the MCP endpoints (#54)
fails_when: a forged, expired or foreign token is accepted, a valid one is refused, an
            unreachable JWKS reads as "invalid" (it must read as "unavailable"), unknown
            scopes from app_metadata are trusted
no_claim: Supabase's real token contents (check before go-live, see docs/MCP_RELEASE_NOTES.md)
"""

from __future__ import annotations

import json
import time
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from mcp.server.mcpserver.exceptions import ToolError

from mcp_server.auth import (
    ANONYMOUS,
    FAIL_INVALID,
    FAIL_MISSING,
    FAIL_UNAVAILABLE,
    INVALID,
    SCOPE_FREE,
    SCOPE_PREMIUM,
    AuthContext,
    Authenticator,
    JwtVerifier,
    extract_bearer,
    require_scope,
)

ISSUER = "https://sb.example.test/auth/v1"
JWKS_URL = f"{ISSUER}/.well-known/jwks.json"
SECRET = "test-jwt-secret-for-unit-tests-only-32chars!"

_RSA = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_EC = ec.generate_private_key(ec.SECP256R1())


def _jwk(private: Any, kid: str, alg: str) -> dict[str, Any]:
    algo = jwt.algorithms.RSAAlgorithm if alg.startswith("RS") else jwt.algorithms.ECAlgorithm
    return {**json.loads(algo.to_jwk(private.public_key())), "kid": kid, "use": "sig", "alg": alg}


class Jwks:
    """A JWKS endpoint whose keys and availability the test controls."""

    def __init__(self, *keys: dict[str, Any]) -> None:
        self.keys = list(keys)
        self.calls = 0
        self.down = False

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            self.calls += 1
            if self.down:
                raise httpx.ConnectError("down", request=request)
            return httpx.Response(200, json={"keys": self.keys})
        return httpx.MockTransport(handler)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _claims(**overrides: Any) -> dict[str, Any]:
    now = int(time.time())
    claims: dict[str, Any] = {"sub": "user-1", "aud": "authenticated", "iss": ISSUER, "iat": now,
                              "exp": now + 3600, "email": "u@example.test", "role": "authenticated"}
    claims.update(overrides)
    return {k: v for k, v in claims.items() if v is not None}


def _rs(claims: dict[str, Any], kid: str = "rsa-1") -> str:
    return jwt.encode(claims, _RSA, algorithm="RS256", headers={"kid": kid})


def _verifier(jwks: Jwks, *, secret: str = "", clock: Clock | None = None) -> JwtVerifier:
    return JwtVerifier(issuer=ISSUER, jwks_url=JWKS_URL, audiences=["authenticated"], hs256_secret=secret,
                       transport=jwks.transport(), clock=clock or Clock())


@pytest.fixture
def jwks() -> Jwks:
    return Jwks(_jwk(_RSA, "rsa-1", "RS256"), _jwk(_EC, "ec-1", "ES256"))


# -- extract_bearer --------------------------------------------------------


def test_extract_bearer() -> None:
    assert extract_bearer("Bearer eyJ.x") == "eyJ.x"
    assert extract_bearer("bearer tok123") == "tok123"
    assert extract_bearer("BEARER tok123") == "tok123"
    assert extract_bearer("") is None
    assert extract_bearer("Basic dXNlcjpwYXNz") is None
    assert extract_bearer("just-a-token") is None
    assert extract_bearer("Bearer    ") is None


# -- JwtVerifier ------------------------------------------------------------


@pytest.mark.asyncio
async def test_rs256_and_es256_tokens_from_the_jwks_are_accepted(jwks: Jwks) -> None:
    v = _verifier(jwks)
    rs = await v.verify(_rs(_claims()))
    es = await v.verify(jwt.encode(_claims(sub="user-2"), _EC, algorithm="ES256", headers={"kid": "ec-1"}))
    assert rs.authenticated and rs.user_id == "user-1" and rs.email == "u@example.test"
    assert es.authenticated and es.user_id == "user-2"
    assert rs.failure is None and rs.auth_method == "session"
    assert jwks.calls == 1, "the JWKS is fetched once and cached"


@pytest.mark.asyncio
@pytest.mark.parametrize("claims", [
    pytest.param(_claims(exp=int(time.time()) - 3600), id="expired"),
    pytest.param(_claims(aud="other"), id="wrong-aud"),
    pytest.param(_claims(iss="https://evil.example/auth/v1"), id="wrong-iss"),
    pytest.param(_claims(exp=None), id="no-exp"),
    pytest.param(_claims(iss=None), id="no-iss"),
    pytest.param(_claims(aud=None), id="no-aud"),
    pytest.param(_claims(sub=None), id="no-sub"),
])
async def test_claims_are_checked(jwks: Jwks, claims: dict[str, Any]) -> None:
    assert (await _verifier(jwks).verify(_rs(claims))).failure == FAIL_INVALID


@pytest.mark.asyncio
async def test_signature_kid_and_alg_are_checked(jwks: Jwks) -> None:
    v = _verifier(jwks)
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert (await v.verify(jwt.encode(_claims(), other, algorithm="RS256", headers={"kid": "rsa-1"}))).failure == FAIL_INVALID
    assert (await v.verify(_rs(_claims(), kid="nope"))).failure == FAIL_INVALID
    assert (await v.verify(jwt.encode(_claims(), _RSA, algorithm="RS256"))).failure == FAIL_INVALID  # no kid
    assert (await v.verify(jwt.encode(_claims(), None, algorithm="none"))).failure == FAIL_INVALID
    assert (await v.verify("garbage")).failure == FAIL_INVALID


@pytest.mark.asyncio
async def test_hs256_only_with_the_legacy_secret(jwks: Jwks) -> None:
    token = jwt.encode(_claims(), SECRET, algorithm="HS256")
    assert (await _verifier(jwks).verify(token)).failure == FAIL_INVALID
    assert (await _verifier(jwks, secret=SECRET).verify(token)).authenticated
    # The legacy path checks the same claims.
    stale = jwt.encode(_claims(iss="https://other.example/auth/v1"), SECRET, algorithm="HS256")
    assert (await _verifier(jwks, secret=SECRET).verify(stale)).failure == FAIL_INVALID


@pytest.mark.asyncio
async def test_rotated_key_is_picked_up_but_unknown_kids_do_not_hammer_the_jwks(jwks: Jwks) -> None:
    clock = Clock()
    v = _verifier(jwks, clock=clock)
    assert (await v.verify(_rs(_claims()))).authenticated
    new_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwks.keys.append(_jwk(new_key, "rsa-2", "RS256"))
    rotated = jwt.encode(_claims(), new_key, algorithm="RS256", headers={"kid": "rsa-2"})
    clock.now += 61
    assert (await v.verify(rotated)).authenticated, "an unknown kid refreshes the JWKS"
    calls = jwks.calls
    for _ in range(5):
        await v.verify(_rs(_claims(), kid="made-up"))
    assert jwks.calls == calls, "no refetch within the refresh interval"


@pytest.mark.asyncio
async def test_jwks_outage_is_unavailable_not_invalid(jwks: Jwks) -> None:
    jwks.down = True
    assert (await _verifier(jwks).verify(_rs(_claims()))).failure == FAIL_UNAVAILABLE


@pytest.mark.asyncio
async def test_scopes_come_from_app_metadata_and_unknown_ones_are_dropped(jwks: Jwks) -> None:
    v = _verifier(jwks)
    free = await v.verify(_rs(_claims()))
    premium = await v.verify(_rs(_claims(app_metadata={"mcp_scopes": [SCOPE_PREMIUM, "admin:everything"]})))
    assert free.scopes == {SCOPE_FREE}
    assert premium.scopes == {SCOPE_FREE, SCOPE_PREMIUM}


# -- Authenticator ----------------------------------------------------------


class _Keys:
    def __init__(self, result: AuthContext) -> None:
        self.result = result
        self.seen: list[str] = []

    async def resolve(self, key: str) -> AuthContext:
        self.seen.append(key)
        return self.result


class _OurTokens:
    """Stands in for OAuthTokenVerifier: tokens starting with "ours_" are this server's."""

    def __init__(self, result: AuthContext) -> None:
        self.result = result

    def is_ours(self, token: str) -> bool:
        return token.startswith("ours_")

    async def verify(self, token: str) -> AuthContext:
        return self.result


@pytest.mark.asyncio
async def test_authenticator_precedence(jwks: Jwks) -> None:
    org = AuthContext(authenticated=True, org_id="o1", auth_method="api_key", failure=None)
    user = AuthContext(authenticated=True, user_id="user-1", auth_method="oauth", failure=None)
    auth = Authenticator(_verifier(jwks), _Keys(org), _OurTokens(user))  # type: ignore[arg-type]
    assert await auth.authenticate({"x-api-key": "gi_k", "authorization": "Bearer ours_1"}) is org
    assert await auth.authenticate({"authorization": "Bearer ours_1"}) is user
    assert (await auth.authenticate({"authorization": "Basic abc"})).failure == FAIL_INVALID
    assert (await auth.authenticate({})).failure == FAIL_MISSING
    assert await auth.authenticate(None) is ANONYMOUS


@pytest.mark.asyncio
async def test_a_supabase_session_token_is_no_login_on_the_mcp_endpoints(jwks: Jwks) -> None:
    """It opens the whole account (password included), so the MCP server never takes one."""
    user = AuthContext(authenticated=True, user_id="user-1", auth_method="oauth", failure=None)
    auth = Authenticator(_verifier(jwks), _Keys(ANONYMOUS), _OurTokens(user))  # type: ignore[arg-type]
    session = _rs(_claims())
    assert (await auth.jwt.verify(session)).auth_method == "session"  # valid as such
    assert await auth.authenticate({"authorization": f"Bearer {session}"}) == INVALID


# -- AuthContext --------------------------------------------------------------


def test_rate_limit_key_prefers_org_then_user() -> None:
    assert AuthContext(org_id="o", user_id="u").rate_limit_key == "org:o"
    assert AuthContext(user_id="u").rate_limit_key == "user:u"
    assert ANONYMOUS.rate_limit_key is None


def test_anonymous_has_no_scopes() -> None:
    """There is no anonymous tier any more: no login, no tools."""
    assert not ANONYMOUS.has_scope(SCOPE_FREE)
    assert not ANONYMOUS.authenticated


# -- require_scope ---------------------------------------------------------


def test_require_scope() -> None:
    require_scope(AuthContext(authenticated=True, scopes=frozenset({SCOPE_FREE, SCOPE_PREMIUM})), SCOPE_PREMIUM)
    with pytest.raises(ToolError) as exc:
        require_scope(AuthContext(authenticated=True, scopes=frozenset({SCOPE_FREE})), SCOPE_PREMIUM)
    body = json.loads(str(exc.value))
    assert body["error"] == "premium_required"
    assert body["required_scope"] == SCOPE_PREMIUM
    assert body["retryable"] is False
    assert "/pricing" in body["fix"] and body["upgrade_url"].endswith("/pricing")
    assert "X-API-Key" not in body["fix"] and "login_url" not in body  # a connector cannot use either


def test_require_scope_when_the_login_could_not_be_checked() -> None:
    with pytest.raises(ToolError) as exc:
        require_scope(AuthContext(failure=FAIL_UNAVAILABLE), SCOPE_PREMIUM)
    body = json.loads(str(exc.value))
    assert body["error"] == "auth_unavailable" and body["retryable"] is True


# -- Session tokens and what is not one -----------------------------------------------
#
# JwtVerifier takes Supabase session tokens only (aud and role "authenticated"). Tokens of
# Supabase's own OAuth server (shaped by hook 069: aud = this server, role anon) were a
# login here until #54; they are not any more.

MCP_AUD = "https://mcp.geo-insights.nl"


def _supabase_oauth_claims(**overrides: Any) -> dict[str, Any]:
    return _claims(**{"aud": MCP_AUD, "role": "anon", "client_id": "claude-ai", **overrides})


@pytest.mark.asyncio
async def test_an_ordinary_supabase_token_is_a_session_login(jwks: Jwks) -> None:
    ctx = await _verifier(jwks).verify(_rs(_claims()))
    assert ctx.authenticated and ctx.auth_method == "session" and ctx.user_id == "user-1"


@pytest.mark.parametrize("claims", [
    pytest.param(_supabase_oauth_claims(), id="supabase-oauth-token"),
    pytest.param(_supabase_oauth_claims(role="authenticated"), id="mcp-aud-role-authenticated"),
    pytest.param(_claims(role="anon"), id="session-aud-role-anon"),
    pytest.param(_claims(role="service_role"), id="session-aud-service-role"),
    pytest.param(_claims(role=None), id="session-aud-no-role"),
])
@pytest.mark.asyncio
async def test_only_session_tokens_pass(jwks: Jwks, claims: dict[str, Any]) -> None:
    assert await _verifier(jwks).verify(_rs(claims)) == INVALID


@pytest.mark.asyncio
async def test_session_tokens_can_be_switched_off(jwks: Jwks) -> None:
    v = JwtVerifier(issuer=ISSUER, jwks_url=JWKS_URL, audiences=[], hs256_secret="",
                    transport=jwks.transport(), clock=Clock())
    assert await v.verify(_rs(_claims())) == INVALID


@pytest.mark.parametrize("extra", [
    pytest.param({"scope": "openid mcp:tools:premium"}, id="scope-claim"),
    pytest.param({"scp": [SCOPE_PREMIUM]}, id="scp-claim"),
    pytest.param({"scopes": [SCOPE_PREMIUM]}, id="scopes-claim"),
    pytest.param({"user_metadata": {"mcp_scopes": [SCOPE_PREMIUM]}}, id="user-metadata"),
    pytest.param({"app_metadata": {"mcp_scopes": "mcp:tools:premium"}}, id="app-metadata-not-a-list"),
])
@pytest.mark.asyncio
async def test_premium_comes_only_from_app_metadata(jwks: Jwks, extra: dict[str, Any]) -> None:
    """A scope claim, or user_metadata (the user can write it), is no premium."""
    ctx = await _verifier(jwks).verify(_rs(_claims(**extra)))
    assert ctx.authenticated
    assert ctx.scopes == frozenset({SCOPE_FREE})


def test_premium_unknown_says_retry() -> None:
    """A valid OAuth login whose premium could not be looked up: retry, not "buy"."""
    with pytest.raises(ToolError) as exc:
        require_scope(AuthContext(authenticated=True, user_id="u", scopes=frozenset({SCOPE_FREE}),
                                  auth_method="oauth", failure=None, entitlement_unknown=True), SCOPE_PREMIUM)
    assert json.loads(str(exc.value))["error"] == "auth_unavailable"


def test_premium_required_points_at_the_premium_endpoint() -> None:
    from mcp_server.config import settings

    bodies = []
    for ctx in (ANONYMOUS, AuthContext(authenticated=True, user_id="u", scopes=frozenset({SCOPE_FREE}),
                                       auth_method="oauth", failure=None)):
        with pytest.raises(ToolError) as exc:
            require_scope(ctx, SCOPE_PREMIUM)
        bodies.append(json.loads(str(exc.value)))
    for body in bodies:
        assert body["error"] == "premium_required" and body["retryable"] is False
    anonymous, free = bodies
    assert anonymous["login_url"] == settings.premium_url == "https://mcp.geo-insights.nl/mcp/premium"
    assert settings.premium_url in anonymous["fix"]  # no login yet: log in there
    assert free["upgrade_url"] == "https://mcp.geo-insights.nl/pricing" and "login_url" not in free
    assert "no need to log in again" in free["fix"]  # logged in, no plan: upgrade, keep the connection
