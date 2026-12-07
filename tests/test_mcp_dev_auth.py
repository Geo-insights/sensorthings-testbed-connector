"""Tests for the local development login (MCP_DEV_AUTH_SECRET + scripts/mcp_dev_token.py).

protects: the dev login stays local: refused at startup unless MCP_RESOURCE_URL is on
          localhost, dev tokens count only from a loopback client with no proxy in between,
          never at /checkout or on paths without a client address
fails_when: a dev token is accepted from a remote or proxied client, the server starts with
            the dev secret and a production URL, a dev token buys something
no_claim: uvicorn's bind address (the client check covers 0.0.0.0 binds)
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import jwt
import pytest

from mcp_server.auth import (
    DEV_ISSUER,
    INVALID,
    SCOPE_PREMIUM,
    AuthContext,
    DevAuthConfigError,
    JwtVerifier,
    check_dev_auth_config,
    is_local_request,
)
from mcp_server.middleware import McpAccessMiddleware, TokenBucketRateLimiter

ROOT = Path(__file__).resolve().parents[1]
SECRET = "d" * 48
LOCAL_URL = "http://127.0.0.1:8030/mcp"
sys.path.insert(0, str(ROOT / "scripts"))
from mcp_dev_token import mint  # noqa: E402

# -- startup refusal ---------------------------------------------------------------


def test_off_without_a_secret():
    """protects=default off; fails_when=production refuses to start without the secret"""
    check_dev_auth_config("", "https://mcp.geo-insights.nl/mcp")


@pytest.mark.parametrize("url", [
    "https://mcp.geo-insights.nl/mcp",
    "https://mcp-staging.geo-insights.nl/mcp",
    "http://192.168.1.20:8030/mcp",
    "http://localhost.evil.example/mcp",
    "",
])
def test_refuses_a_non_local_resource_url(url: str):
    """protects=lock 1; fails_when=the dev login runs with a public resource URL"""
    with pytest.raises(DevAuthConfigError, match="not on localhost"):
        check_dev_auth_config(SECRET, url)


@pytest.mark.parametrize("url", ["http://127.0.0.1:8030/mcp", "http://localhost:8030/mcp", "http://[::1]:8030/mcp"])
def test_accepts_a_local_resource_url(url: str):
    check_dev_auth_config(SECRET, url)


def test_refuses_a_short_secret():
    with pytest.raises(DevAuthConfigError, match="at least 32"):
        check_dev_auth_config("short", "http://127.0.0.1:8030/mcp")


def _import_server(env_extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("MCP_")}
    env.update({"CONNECTOR_SKIP_DOTENV": "1", **env_extra})
    return subprocess.run([sys.executable, "-c", "import mcp_server.server"], env=env, cwd=str(ROOT),
                          capture_output=True, text=True, timeout=120)


def test_server_will_not_start_with_the_secret_and_the_production_url():
    """protects=lock 1 end to end; fails_when=uvicorn could import the app"""
    out = _import_server({"MCP_DEV_AUTH_SECRET": SECRET})  # MCP_RESOURCE_URL defaults to production
    assert out.returncode != 0
    assert "DevAuthConfigError" in out.stderr


def test_server_starts_with_the_secret_on_localhost():
    out = _import_server({"MCP_DEV_AUTH_SECRET": SECRET, "MCP_RESOURCE_URL": "http://127.0.0.1:8030/mcp"})
    assert out.returncode == 0, out.stderr


# -- token checks ------------------------------------------------------------------


def _verifier(dev_secret: str = SECRET) -> JwtVerifier:
    return JwtVerifier(issuer="https://proj.supabase.co/auth/v1", jwks_url="https://proj.supabase.co/jwks",
                       audiences=["authenticated"], hs256_secret="supabase-legacy-secret-" + "x" * 20,
                       dev_secret=dev_secret, dev_audience=LOCAL_URL)


@pytest.mark.asyncio
async def test_dev_token_from_the_script_is_accepted():
    caller = await _verifier().verify(mint(SECRET, user="alice", tier="premium", hours=1, audience=LOCAL_URL))
    assert caller.authenticated and caller.auth_method == "dev"
    assert caller.user_id == "dev-alice"
    assert caller.has_scope(SCOPE_PREMIUM)


@pytest.mark.asyncio
async def test_free_dev_token_has_no_premium_scope():
    caller = await _verifier().verify(mint(SECRET, user="bob", tier="free", hours=1, audience=LOCAL_URL))
    assert caller.authenticated and not caller.has_scope(SCOPE_PREMIUM)


@pytest.mark.asyncio
async def test_dev_token_refused_when_the_dev_login_is_off():
    """protects=default off; fails_when=a dev token works without MCP_DEV_AUTH_SECRET"""
    token = mint(SECRET, user="alice", tier="premium", hours=1, audience=LOCAL_URL)
    assert await _verifier(dev_secret="").verify(token) is INVALID


@pytest.mark.asyncio
async def test_dev_token_with_another_secret_is_refused():
    token = mint("e" * 48, user="alice", tier="premium", hours=1, audience=LOCAL_URL)
    assert await _verifier().verify(token) is INVALID


@pytest.mark.asyncio
async def test_expired_dev_token_is_refused():
    token = mint(SECRET, user="alice", tier="free", hours=-1, audience=LOCAL_URL)
    assert await _verifier().verify(token) is INVALID


@pytest.mark.asyncio
async def test_dev_token_for_another_audience_is_refused():
    """protects=lock 4; fails_when=a dev token minted for the shared 'authenticated' audience
    or another server's URL passes here"""
    for aud in ("authenticated", "http://127.0.0.1:9999/mcp"):
        token = mint(SECRET, user="alice", tier="premium", hours=1, audience=aud)
        assert await _verifier().verify(token) is INVALID


@pytest.mark.asyncio
async def test_dev_secret_cannot_sign_a_supabase_token():
    """protects=issuer separation; fails_when=the dev secret passes for a real Supabase login"""
    now = int(time.time())
    token = jwt.encode({"sub": "u", "aud": "authenticated", "iss": "https://proj.supabase.co/auth/v1",
                        "iat": now, "exp": now + 600}, SECRET, algorithm="HS256")
    assert await _verifier().verify(token) is INVALID


# -- where a dev token counts --------------------------------------------------------


@pytest.mark.parametrize(("client", "headers", "local"), [
    ("127.0.0.1", {"host": "127.0.0.1:8030"}, True),
    ("127.0.0.1", {"host": "localhost:8030"}, True),
    ("::1", {"host": "[::1]:8030"}, True),
    ("10.0.0.5", {"host": "127.0.0.1:8030"}, False),          # another machine
    ("172.18.0.3", {"host": "mcp.geo-insights.nl"}, False),  # Caddy in a container
    ("127.0.0.1", {"host": "mcp.geo-insights.nl"}, False),   # a proxy on the same host
    ("127.0.0.1", {"host": "127.0.0.1:8030", "x-forwarded-for": "203.0.113.9"}, False),
    ("127.0.0.1", {"host": "127.0.0.1:8030", "forwarded": "for=203.0.113.9"}, False),
    (None, {"host": "127.0.0.1:8030"}, False),
])
def test_is_local_request(client: str | None, headers: dict[str, str], local: bool):
    assert is_local_request(client, headers) is local


class _DevCaller:
    async def authenticate(self, headers):  # type: ignore[no-untyped-def]
        return AuthContext(authenticated=True, user_id="dev-alice", auth_method="dev", failure=None)


async def _status(client_ip: str, headers: list[tuple[bytes, bytes]]) -> int:
    async def app(scope, receive, send):  # type: ignore[no-untyped-def]
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    mw = McpAccessMiddleware(app, authenticator=lambda: _DevCaller(),  # type: ignore[arg-type,return-value]
                             limiter=TokenBucketRateLimiter(rpm=100, authenticated_rpm=100))
    sent: list[dict] = []  # type: ignore[type-arg]

    async def receive():  # type: ignore[no-untyped-def]
        return {"type": "http.request", "body": b""}

    async def send(message):  # type: ignore[no-untyped-def]
        sent.append(message)

    await mw({"type": "http", "path": "/mcp", "method": "POST", "headers": headers,
              "client": (client_ip, 50000)}, receive, send)
    return int(sent[0]["status"])


@pytest.mark.asyncio
async def test_middleware_lets_a_local_dev_caller_in():
    assert await _status("127.0.0.1", [(b"host", b"127.0.0.1:8030")]) == 200


@pytest.mark.asyncio
@pytest.mark.parametrize(("ip", "headers"), [
    ("10.0.0.5", [(b"host", b"127.0.0.1:8030")]),
    ("127.0.0.1", [(b"host", b"mcp.geo-insights.nl")]),
    ("127.0.0.1", [(b"host", b"127.0.0.1:8030"), (b"x-forwarded-for", b"203.0.113.9")]),
])
async def test_middleware_refuses_a_dev_caller_that_is_not_local(ip: str, headers: list[tuple[bytes, bytes]]):
    """protects=lock 2; fails_when=a dev token works through a proxy or from another machine"""
    assert await _status(ip, headers) == 401


def test_checkout_refuses_a_dev_token():
    """protects=lock 3; fails_when=a test token starts a Stripe checkout"""
    from test_mcp_payments import _checkout_app

    caller = AuthContext(authenticated=True, user_id="dev-alice", auth_method="dev", failure=None)
    client = _checkout_app(caller)
    with patch("mcp_server.stripe_webhook.settings") as mock_settings, \
            patch("mcp_server.stripe_webhook.stripe.checkout.Session.create") as create:
        mock_settings.stripe_secret_key = "sk_test_xxx"
        mock_settings.stripe_price_id = "price_test_123"
        resp = client.post("/checkout", json={}, headers={"Authorization": "Bearer dev"})
    assert resp.status_code == 401
    create.assert_not_called()


def test_token_script_needs_a_secret():
    env = {k: v for k, v in os.environ.items() if k != "MCP_DEV_AUTH_SECRET"}
    out = subprocess.run([sys.executable, str(ROOT / "scripts" / "mcp_dev_token.py")], env=env,
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 2
    assert "MCP_DEV_AUTH_SECRET" in out.stderr


def test_dev_issuer_is_not_a_url():
    """No real authorization server can be configured with this issuer by accident."""
    assert DEV_ISSUER.startswith("urn:")
