"""Tests for MCP server middleware (rate limiter + request logger).

protects: rate limiting behavior, logging output format
fails_when: rate limit not enforced, log fields missing
no_claim: real IP extraction, real user-agent parsing
"""

from __future__ import annotations

import json
from io import StringIO

import pytest

from mcp_server.middleware import (
    RequestLogger,
    TokenBucketRateLimiter,
    is_crawler,
)

# -- is_crawler ------------------------------------------------------------

def test_is_crawler_googlebot():
    """protects=bot detection; fails_when=Googlebot not detected; no_claim=none"""
    assert is_crawler("Mozilla/5.0 (compatible; Googlebot/2.1)") is True


def test_is_crawler_claude():
    """protects=non-bot pass-through; fails_when=Claude flagged as bot; no_claim=none"""
    assert is_crawler("Claude/1.0") is False


def test_is_crawler_gptbot():
    """protects=GPTBot detection; fails_when=GPTBot not detected; no_claim=none"""
    assert is_crawler("GPTBot/1.0") is True


def test_is_crawler_empty():
    """protects=empty UA handling; fails_when=crash on empty; no_claim=none"""
    assert is_crawler("") is False


# -- TokenBucketRateLimiter ------------------------------------------------

def test_rate_limiter_allows_under_limit():
    """protects=normal requests pass; fails_when=blocked under limit; no_claim=none"""
    limiter = TokenBucketRateLimiter(rpm=10, anonymous_rpm=0)
    for _ in range(10):
        allowed, _ = limiter.check("1.2.3.4")
        assert allowed is True


def test_rate_limiter_blocks_over_limit():
    """protects=rate limit enforcement; fails_when=request 11 passes at rpm=10; no_claim=timing"""
    limiter = TokenBucketRateLimiter(rpm=10, anonymous_rpm=0)
    for _ in range(10):
        limiter.check("1.2.3.4")
    allowed, retry_after = limiter.check("1.2.3.4")
    assert allowed is False
    assert retry_after > 0


def test_rate_limiter_per_ip():
    """protects=per-IP isolation; fails_when=one IP blocks another; no_claim=none"""
    limiter = TokenBucketRateLimiter(rpm=1, anonymous_rpm=0)
    limiter.check("1.1.1.1")  # Consumes IP1's token
    allowed, _ = limiter.check("2.2.2.2")  # IP2 should still have tokens
    assert allowed is True


def test_rate_limiter_disabled_at_zero():
    """protects=RPM=0 disables; fails_when=blocked when disabled; no_claim=none"""
    limiter = TokenBucketRateLimiter(rpm=0, anonymous_rpm=0)
    for _ in range(1000):
        allowed, _ = limiter.check("1.2.3.4")
        assert allowed is True


def test_rate_limiter_returns_retry_seconds():
    """protects=retry-after value; fails_when=negative or zero; no_claim=exact timing"""
    limiter = TokenBucketRateLimiter(rpm=60, anonymous_rpm=0)  # 1 per second
    for _ in range(60):
        limiter.check("1.2.3.4")
    _, retry_after = limiter.check("1.2.3.4")
    assert retry_after >= 1


# -- RequestLogger ---------------------------------------------------------

def test_request_logger_output_format():
    """protects=log JSON shape; fails_when=missing fields or invalid JSON; no_claim=none"""
    buf = StringIO()
    logger = RequestLogger()
    logger._stdout = buf

    logger.log("list_sources", 42, "1.2.3.4", "Claude/1.0", "ok")

    output = buf.getvalue().strip()
    record = json.loads(output)
    assert record["tool"] == "list_sources"
    assert record["latency_ms"] == 42
    assert record["ip"] == "1.2.3.4"
    assert record["user_agent"] == "Claude/1.0"
    assert record["status"] == "ok"
    assert record["crawler"] is False
    assert "ts" in record


def test_request_logger_flags_crawler():
    """protects=crawler flag in logs; fails_when=Googlebot not flagged; no_claim=none"""
    buf = StringIO()
    logger = RequestLogger()
    logger._stdout = buf

    logger.log("get_parameters", 5, "1.2.3.4", "Googlebot/2.1", "ok")

    record = json.loads(buf.getvalue().strip())
    assert record["crawler"] is True


# -- McpAccessMiddleware: login, rate limit per org > user > IP --------------------

import dataclasses  # noqa: E402

from mcp_server.auth import FAIL_INVALID, FAIL_UNAVAILABLE, SCOPE_FREE, AuthContext  # noqa: E402
from mcp_server.middleware import McpAccessMiddleware  # noqa: E402


class _Callers:
    """Header 'x-who' picks the caller: 'org:<id>', 'user:<id>' and 'oauth:<id>' (our OAuth
    token), 'session:<id>' (a Supabase session token), 'bad', 'down' or nothing (anonymous)."""

    async def authenticate(self, headers):  # type: ignore[no-untyped-def]
        who = headers.get("x-who", "")
        if who.startswith("org:"):
            return AuthContext(authenticated=True, org_id=who[4:], user_id=None, auth_method="api_key",
                               scopes=frozenset({SCOPE_FREE}), failure=None)
        if who.startswith("user:"):
            return AuthContext(authenticated=True, user_id=who[5:], auth_method="oauth",
                               scopes=frozenset({SCOPE_FREE}), failure=None)
        if who.startswith("session:"):
            return AuthContext(authenticated=True, user_id=who[8:], auth_method="session",
                               scopes=frozenset({SCOPE_FREE}), failure=None)
        if who.startswith("oauth:"):
            return AuthContext(authenticated=True, user_id=who[6:], role="anon", client_id="c1",
                               auth_method="oauth", scopes=frozenset({SCOPE_FREE}), failure=None)
        if who == "bad":
            return AuthContext(failure=FAIL_INVALID)
        if who == "down":
            return AuthContext(failure=FAIL_UNAVAILABLE)
        return AuthContext()


async def _call(mw: McpAccessMiddleware, *, who: str = "", ip: str = "10.0.0.1",
                xff: str | None = None, path: str = "/mcp") -> tuple[int, dict[str, str], dict]:  # type: ignore[type-arg]
    headers = [(b"x-who", who.encode())] if who else []
    if xff:
        headers.append((b"x-forwarded-for", xff.encode()))
    scope = {"type": "http", "path": path, "method": "POST", "headers": headers, "client": (ip, 1234)}
    sent: list[dict] = []  # type: ignore[type-arg]

    async def receive():  # type: ignore[no-untyped-def]
        return {"type": "http.request", "body": b""}

    async def send(message):  # type: ignore[no-untyped-def]
        sent.append(message)

    await mw(scope, receive, send)
    start = sent[0]
    hdrs = {k.decode(): v.decode() for k, v in start.get("headers", [])}
    return start["status"], hdrs, _seen[-1]["state"] if start["status"] == 200 and _seen else {}


_seen: list[dict] = []  # type: ignore[type-arg]  # scopes the app behind the middleware got


async def _ok_app(scope, receive, send):  # type: ignore[no-untyped-def]
    _seen.append(scope)
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"{}"})


def _mw(rpm: int = 2, *, anonymous_rpm: int = 0) -> McpAccessMiddleware:
    return McpAccessMiddleware(_ok_app, authenticator=lambda: _Callers(),
                               limiter=TokenBucketRateLimiter(rpm=rpm, authenticated_rpm=rpm,
                                                              anonymous_rpm=anonymous_rpm),
                               public_path="/mcp", premium_path="/mcp/premium")


@pytest.mark.asyncio
async def test_users_of_one_org_share_the_org_bucket() -> None:
    mw = _mw(rpm=2)
    assert (await _call(mw, who="org:acme", ip="1.1.1.1"))[0] == 200
    assert (await _call(mw, who="org:acme", ip="2.2.2.2"))[0] == 200
    status, headers, _ = await _call(mw, who="org:acme", ip="3.3.3.3")
    assert status == 429
    assert int(headers["retry-after"]) >= 1
    assert (await _call(mw, who="org:other", ip="3.3.3.3"))[0] == 200


@pytest.mark.asyncio
async def test_users_behind_one_ip_have_their_own_buckets() -> None:
    mw = _mw(rpm=1)
    assert (await _call(mw, who="user:a"))[0] == 200
    assert (await _call(mw, who="user:b"))[0] == 200
    assert (await _call(mw, who="user:a"))[0] == 429


@pytest.mark.asyncio
async def test_anonymous_callers_on_mcp_are_served_and_limited_per_ip() -> None:
    mw = _mw(rpm=1)
    assert (await _call(mw, ip="9.9.9.9"))[0] == 200
    assert (await _call(mw, ip="9.9.9.9"))[0] == 429
    assert (await _call(mw, ip="8.8.8.8"))[0] == 200


@pytest.mark.asyncio
async def test_anonymous_limit_is_stricter_than_the_login_limit() -> None:
    mw = _mw(rpm=10, anonymous_rpm=2)
    assert [(await _call(mw, ip="7.7.7.7"))[0] for _ in range(3)] == [200, 200, 429]
    assert [(await _call(mw, who="user:a", ip="7.7.7.7"))[0] for _ in range(3)] == [200, 200, 200]
    status, _, _ = await _call(mw, ip="7.7.7.7")
    assert status == 429


def test_rpm_for_uses_the_anonymous_limit_without_a_login() -> None:
    assert TokenBucketRateLimiter(rpm=100, authenticated_rpm=500, anonymous_rpm=120).rpm_for(authenticated=False) == 120
    assert TokenBucketRateLimiter(rpm=100, authenticated_rpm=500, anonymous_rpm=0).rpm_for(authenticated=False) == 100
    assert TokenBucketRateLimiter(rpm=100, authenticated_rpm=500, anonymous_rpm=120).rpm_for(authenticated=True) == 500
    assert not TokenBucketRateLimiter(rpm=0, authenticated_rpm=500, anonymous_rpm=120).enabled


def test_anonymous_default_leaves_room_for_a_shared_office_ip() -> None:
    """Government users sit behind shared office IPs: 30/min would throttle a municipality."""
    from mcp_server.config import settings

    assert settings.rate_limit_anonymous_rpm >= 120


@pytest.mark.asyncio
async def test_bad_credentials_are_rate_limited_by_ip_before_the_401() -> None:
    mw = _mw(rpm=1)
    assert (await _call(mw, who="bad", ip="9.9.9.9"))[0] == 401
    assert (await _call(mw, who="bad", ip="9.9.9.9"))[0] == 429  # guessing keys costs a token too


@pytest.mark.asyncio
async def test_invalid_credentials_on_mcp_are_401_without_metadata() -> None:
    status, headers, _ = await _call(_mw(), who="bad")
    assert status == 401
    assert headers["www-authenticate"].startswith("Bearer ")
    assert 'error="invalid_token"' in headers["www-authenticate"]
    assert "resource_metadata" not in headers["www-authenticate"]


@pytest.mark.asyncio
async def test_premium_endpoint_needs_a_login_and_points_at_its_metadata() -> None:
    status, headers, _ = await _call(_mw(), path="/mcp/premium")
    assert status == 401
    assert "/.well-known/oauth-protected-resource/mcp/premium" in headers["www-authenticate"]
    assert "error=" not in headers["www-authenticate"]


@pytest.mark.parametrize("path", ["/mcp", "/mcp/premium"])
@pytest.mark.asyncio
async def test_session_tokens_are_refused_on_both_endpoints(path: str) -> None:
    """Second lock: the Authenticator already refuses them (#54)."""
    status, headers, _ = await _call(_mw(), who="session:a", path=path)
    assert status == 401
    assert 'error="invalid_token"' in headers["www-authenticate"]


@pytest.mark.parametrize("path", ["/mcp/premium", "/mcp/premium/"])
@pytest.mark.asyncio
async def test_premium_endpoint_hands_oauth_callers_to_the_one_transport(path: str) -> None:
    status, _, state = await _call(_mw(), who="oauth:u2", path=path)
    assert status == 200
    assert _seen[-1]["path"] == "/mcp" and _seen[-1]["raw_path"] == b"/mcp"
    assert state["mcp_caller"].auth_method == "oauth"
    assert state["mcp_endpoint"] == "premium"


@pytest.mark.asyncio
async def test_login_check_down_is_503() -> None:
    status, headers, _ = await _call(_mw(), who="down")
    assert status == 503 and headers["retry-after"] == "30"


@pytest.mark.asyncio
async def test_caller_and_ip_are_left_for_the_tools() -> None:
    status, _, state = await _call(_mw(), who="user:a", ip="5.5.5.5")
    assert status == 200
    assert state["mcp_caller"].user_id == "a"
    assert state["mcp_client_ip"] == "5.5.5.5"


@pytest.mark.asyncio
async def test_forwarded_for_is_only_trusted_when_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    from mcp_server import middleware

    _, _, state = await _call(_mw(), who="user:a", ip="172.18.0.2", xff="6.6.6.6")
    assert state["mcp_client_ip"] == "172.18.0.2"
    monkeypatch.setattr(middleware, "settings", dataclasses.replace(middleware.settings, trust_forwarded_for=True))
    _, _, state = await _call(_mw(), who="user:a", ip="172.18.0.2", xff="1.2.3.4, 6.6.6.6")
    assert state["mcp_client_ip"] == "6.6.6.6"  # the hop our proxy saw, not the spoofable first entry


def test_bucket_count_is_bounded() -> None:
    limiter = TokenBucketRateLimiter(rpm=10, max_buckets=100)
    for i in range(1000):
        limiter.check_key(f"ip:{i}", 10)
    assert len(limiter._buckets) == 100


@pytest.mark.asyncio
async def test_other_paths_pass_through() -> None:
    mw = _mw()
    scope = {"type": "http", "path": "/health", "method": "GET", "headers": [], "client": ("1.1.1.1", 1)}
    sent: list[dict] = []  # type: ignore[type-arg]

    async def receive():  # type: ignore[no-untyped-def]
        return {"type": "http.request"}

    async def send(message):  # type: ignore[no-untyped-def]
        sent.append(message)

    await mw(scope, receive, send)
    assert sent[0]["status"] == 200
