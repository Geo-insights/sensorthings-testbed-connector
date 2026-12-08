"""Supabase's custom access token hook, checked against the real project (opt-in).

The hook (built in geo-insights-platform, #52 review 2026-12-07) gives every access token
with a ``client_id`` aud = https://mcp.geo-insights.nl and role anon. This server relies on
that, and so do the platform API and monitoring, which refuse such tokens because they
check aud = "authenticated". None of it can be faked here, so these tests talk to the
real project and are skipped unless their environment variables are set:

    MCP_LIVE_SUPABASE_URL          https://<project>.supabase.co
    MCP_LIVE_OAUTH_CLIENT_ID       a client registered with Supabase's OAuth server
    MCP_LIVE_OAUTH_REFRESH_TOKEN   a refresh token from a login with that client
    MCP_LIVE_OAUTH_CLIENT_SECRET   only for a confidential client
    MCP_LIVE_PLATFORM_API_URL      a platform API URL that needs a login (GET)
    MCP_LIVE_MONITORING_URL        a monitoring URL that needs a login (GET)
    MCP_LIVE_MCP_AUDIENCE          default https://mcp.geo-insights.nl

    python -m pytest tests/mcp_contract/test_oauth_hook_live.py -v

Supabase rotates refresh tokens: one run uses up MCP_LIVE_OAUTH_REFRESH_TOKEN, so log in
again for the next run. The tests write nothing else, print no token, and never send the
token anywhere but Supabase's token endpoint and the two URLs above.

protects: a refreshed OAuth token keeps aud = this server and role anon (a refresh that
          skips the hook would hand out a full "authenticated" token); the platform API
          and monitoring refuse a hook-issued token
fails_when: the hook is off, skips refreshes, or the other services accept its tokens
"""

from __future__ import annotations

import os
from typing import Any

import httpx
import jwt
import pytest

SUPABASE_URL = os.environ.get("MCP_LIVE_SUPABASE_URL", "").rstrip("/")
CLIENT_ID = os.environ.get("MCP_LIVE_OAUTH_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("MCP_LIVE_OAUTH_CLIENT_SECRET", "")
REFRESH_TOKEN = os.environ.get("MCP_LIVE_OAUTH_REFRESH_TOKEN", "")
PLATFORM_API_URL = os.environ.get("MCP_LIVE_PLATFORM_API_URL", "")
MONITORING_URL = os.environ.get("MCP_LIVE_MONITORING_URL", "")
MCP_AUDIENCE = os.environ.get("MCP_LIVE_MCP_AUDIENCE", "https://mcp.geo-insights.nl")

pytestmark = pytest.mark.skipif(
    not (SUPABASE_URL and CLIENT_ID and REFRESH_TOKEN),
    reason="live OAuth hook test: set MCP_LIVE_SUPABASE_URL, MCP_LIVE_OAUTH_CLIENT_ID "
           "and MCP_LIVE_OAUTH_REFRESH_TOKEN",
)


@pytest.fixture(scope="module")
def refreshed() -> dict[str, Any]:
    """One refresh_token grant at Supabase's OAuth token endpoint (rotates the refresh token)."""
    form = {"grant_type": "refresh_token", "refresh_token": REFRESH_TOKEN, "client_id": CLIENT_ID}
    if CLIENT_SECRET:
        form["client_secret"] = CLIENT_SECRET
    resp = httpx.post(f"{SUPABASE_URL}/auth/v1/oauth/token", data=form, timeout=20)
    assert resp.status_code == 200, f"token endpoint answered {resp.status_code}"
    body: dict[str, Any] = resp.json()
    assert body.get("access_token"), "no access_token in the token response"
    return body


def _claims(token: str) -> dict[str, Any]:
    # Signature not checked: this test asks what the hook put in, not who signed it.
    claims: dict[str, Any] = jwt.decode(token, options={"verify_signature": False})
    return claims


def test_a_refreshed_oauth_token_is_still_shaped_by_the_hook(refreshed: dict[str, Any]) -> None:
    claims = _claims(refreshed["access_token"])
    aud = claims.get("aud")
    assert (aud == MCP_AUDIENCE) or (isinstance(aud, list) and aud == [MCP_AUDIENCE]), f"aud is {aud!r}"
    assert claims.get("role") == "anon", f"role is {claims.get('role')!r}"
    assert claims.get("client_id") == CLIENT_ID
    assert claims.get("iss") == f"{SUPABASE_URL}/auth/v1"
    assert claims.get("sub")
    assert isinstance(claims.get("app_metadata"), dict)


@pytest.mark.parametrize("name,url", [("platform API", PLATFORM_API_URL), ("monitoring", MONITORING_URL)])
def test_other_services_refuse_a_hook_issued_token(refreshed: dict[str, Any], name: str, url: str) -> None:
    if not url:
        pytest.skip(f"set the {name} URL to check it")
    resp = httpx.get(url, headers={"Authorization": f"Bearer {refreshed['access_token']}"}, timeout=20)
    assert resp.status_code in (401, 403), f"{name} answered {resp.status_code} to an MCP token"
