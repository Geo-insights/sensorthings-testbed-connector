"""Login, rate limiting and request logging around the MCP transport.

``McpAccessMiddleware`` sits in front of the two MCP endpoints, which serve the same MCP
server:

- ``/mcp``: anonymous use allowed. A login (token or API key) is optional.
- ``settings.premium_path`` (``/mcp/premium``): a login is required; this is where OAuth
  clients such as claude.ai log in, since they start OAuth only after a 401.

For every HTTP request there it:

1. works out the caller (``Authenticator``: API key or access token),
2. rate-limits per organization, else per user, else per client IP (429 + Retry-After);
   a caller without a login gets the stricter anonymous limit,
3. answers 503 when a login could not be checked, and 401 when credentials are present
   but invalid or expired (both endpoints, Supabase session tokens included: they are
   not issued for this server, #54), or when there is no login on the premium
   endpoint. Only the premium
   endpoint's 401 points at protected resource metadata (RFC 9728),
4. leaves the caller and client IP in the ASGI scope's state, where tool handlers read
   them (``caller_from_request``) for tier checks and the request log, and hands premium
   requests to the transport as /mcp.

Other paths (/health, /freshness, the metadata itself, the HTML pages) pass through.
"""

from __future__ import annotations

import json
import logging
import sys
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from typing import Any

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from mcp_server.auth import (
    FAIL_INVALID,
    INVALID,
    SCOPE_FREE,
    AuthContext,
    Authenticator,
    is_local_request,
)
from mcp_server.config import settings

logger = logging.getLogger(__name__)

STATE_CALLER = "mcp_caller"
STATE_CLIENT_IP = "mcp_client_ip"
STATE_USER_AGENT = "mcp_user_agent"
STATE_ENDPOINT = "mcp_endpoint"

# Known crawler/bot user-agent substrings
_BOT_SIGNATURES = frozenset({
    "googlebot", "gptbot", "bytespider", "bingbot", "yandexbot",
    "baiduspider", "duckduckbot", "facebookexternalhit", "twitterbot",
    "slurp", "linkedinbot", "semrushbot", "ahrefsbot", "mj12bot",
    "dotbot", "petalbot", "sogou", "exabot",
})


def is_crawler(user_agent: str) -> bool:
    ua_lower = user_agent.lower()
    return any(sig in ua_lower for sig in _BOT_SIGNATURES)


class TokenBucketRateLimiter:
    """Token buckets keyed by caller ("org:..", "user:..", "ip:..").

    Each bucket holds up to ``rpm`` tokens and refills at ``rpm`` per minute. RPM=0
    disables limiting (local runs). The number of buckets is bounded (least recently
    used goes first), so a flood of distinct IPs or keys cannot grow memory without limit.
    """

    def __init__(
        self,
        rpm: int = settings.rate_limit_rpm,
        authenticated_rpm: int = settings.rate_limit_authenticated_rpm,
        anonymous_rpm: int = settings.rate_limit_anonymous_rpm,
        *,
        max_buckets: int = 50_000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._rpm = rpm
        self._authenticated_rpm = authenticated_rpm
        self._anonymous_rpm = anonymous_rpm
        self._max = max_buckets
        self._clock = clock
        self._buckets: OrderedDict[str, list[float]] = OrderedDict()  # key -> [tokens, last_refill, rpm]

    @property
    def enabled(self) -> bool:
        return self._rpm > 0

    @property
    def limit(self) -> int:
        return self._rpm

    def rpm_for(self, *, authenticated: bool) -> int:
        """Requests per minute for a signed-in caller or one known only by IP.

        Without a login: the anonymous limit, or the general one when that is 0."""
        if authenticated:
            return self._authenticated_rpm
        return self._anonymous_rpm if self._anonymous_rpm > 0 else self._rpm

    def check_key(self, key: str, rpm: int) -> tuple[bool, int]:
        """Take one token from ``key``'s bucket. Returns (allowed, retry_after_seconds)."""
        if rpm <= 0:
            return True, 0
        now = self._clock()
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = [float(rpm), now, float(rpm)]
            self._buckets[key] = bucket
            while len(self._buckets) > self._max:
                self._buckets.popitem(last=False)
        else:
            self._buckets.move_to_end(key)
            if bucket[2] != rpm:  # tier changed (e.g. plan upgraded)
                bucket[0] = min(float(rpm), bucket[0])
                bucket[2] = float(rpm)
        bucket[0] = min(float(rpm), bucket[0] + (now - bucket[1]) * (rpm / 60.0))
        bucket[1] = now
        if bucket[0] >= 0.999:
            bucket[0] -= 1.0
            return True, 0
        return False, int((1.0 - bucket[0]) / (rpm / 60.0)) + 1

    def check(self, ip: str, *, authenticated: bool = False) -> tuple[bool, int]:
        """Per-IP check with the anonymous or authenticated limit (kept for callers by IP)."""
        if not self.enabled:
            return True, 0
        return self.check_key(f"auth:{ip}" if authenticated else ip, self.rpm_for(authenticated=authenticated))


class RequestLogger:
    """One structured JSON line per tool call on stdout. No tokens, keys or e-mail addresses."""

    def __init__(self) -> None:
        self._stdout = sys.stdout

    def log(
        self,
        tool_name: str,
        latency_ms: int,
        ip: str,
        user_agent: str,
        status: str,
        *,
        authenticated: bool = False,
        user_id: str | None = None,
        org_id: str | None = None,
        auth_method: str | None = None,
        client_id: str | None = None,
        error_code: str | None = None,
    ) -> None:
        record: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "tool": tool_name,
            "latency_ms": latency_ms,
            "ip": ip,
            "user_agent": user_agent,
            "status": status,
            "crawler": is_crawler(user_agent),
            "authenticated": authenticated,
        }
        for key, value in (("user_id", user_id), ("org_id", org_id), ("auth_method", auth_method),
                           ("client_id", client_id), ("error_code", error_code)):
            if value:
                record[key] = value
        try:
            self._stdout.write(json.dumps(record) + "\n")
            self._stdout.flush()
        except Exception:
            pass  # Never let logging break the request


rate_limiter = TokenBucketRateLimiter()
request_logger = RequestLogger()


def client_ip(scope: Scope, headers: Mapping[str, str]) -> str:
    """The caller's IP: the last X-Forwarded-For hop when a trusted proxy sets it."""
    if settings.trust_forwarded_for:
        forwarded = headers.get("x-forwarded-for", "")
        hops = [h.strip() for h in forwarded.split(",") if h.strip()]
        if hops:
            return hops[-1]
    client = scope.get("client")
    return str(client[0]) if client else ""


def www_authenticate(failure: str | None, *, premium: bool) -> str:
    """The challenge. Only the premium endpoint names its metadata (and so starts OAuth)."""
    parts = []
    if premium:
        parts.append(f'resource_metadata="{settings.premium_metadata_url}", scope="{SCOPE_FREE}"')
    if failure == FAIL_INVALID:
        parts.append('error="invalid_token", error_description="The access token or API key is not valid"')
    return "Bearer " + ", ".join(parts)


async def _send_json(send: Send, status: int, body: dict[str, Any], headers: dict[str, str]) -> None:
    payload = json.dumps(body).encode()
    raw = [(b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode())]
    raw += [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    await send({"type": "http.response.start", "status": status, "headers": raw})
    await send({"type": "http.response.body", "body": payload})


class McpAccessMiddleware:
    """ASGI middleware: login, rate limit and caller identity for the MCP endpoint."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        authenticator: Callable[[], Authenticator],
        limiter: TokenBucketRateLimiter | None = None,
        public_path: str | None = None,
        premium_path: str | None = None,
    ) -> None:
        self.app = app
        self._authenticator = authenticator
        self._limiter = limiter or rate_limiter
        self._public = (public_path or settings.public_mcp_path).rstrip("/")
        premium = (premium_path or settings.premium_path).rstrip("/")
        self._public_paths = {self._public, self._public + "/"}
        self._premium_paths = {premium, premium + "/"}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path") if scope["type"] == "http" else None
        premium = path in self._premium_paths
        if not premium and path not in self._public_paths:
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        ip = client_ip(scope, headers)
        caller = await self._authenticator().authenticate(headers)
        if caller.auth_method == "dev":
            client = scope.get("client")
            if not is_local_request(str(client[0]) if client else None, headers):
                caller = INVALID
        if caller.auth_method == "session":
            # A Supabase session token was issued for the platform, not for this server
            # (MCP spec: tokens must be issued for the resource they are used at). The
            # Authenticator already refuses one; this stays as a second lock.
            caller = INVALID

        bucket = caller.rate_limit_key or f"ip:{ip}"
        rpm = self._limiter.rpm_for(authenticated=caller.authenticated) if self._limiter.enabled else 0
        allowed, retry_after = self._limiter.check_key(bucket, rpm)
        if not allowed:
            await _send_json(send, 429, {
                "error": "rate_limit_exceeded",
                "message": f"Rate limit of {rpm} requests per minute exceeded",
                "fix": f"Wait {retry_after} seconds before retrying"
                       + ("" if caller.authenticated else f", or log in at {settings.premium_url} for a higher limit"),
                "retry_after_seconds": retry_after,
            }, {"Retry-After": str(retry_after)})
            return

        if caller.auth_unavailable:
            await _send_json(send, 503, {
                "error": "auth_unavailable",
                "message": "Your login could not be checked right now.",
                "fix": "Retry in 30 seconds.",
                "retry_after_seconds": 30,
            }, {"Retry-After": "30"})
            return
        if caller.failure == FAIL_INVALID or (premium and not caller.authenticated):
            invalid = caller.failure == FAIL_INVALID
            await _send_json(send, 401, {
                "error": "invalid_token" if invalid else "unauthorized",
                "message": "The access token or API key is not valid (expired, revoked, or not "
                           "issued for this endpoint)." if invalid else
                           "This endpoint needs a login: an OAuth access token (Authorization: Bearer) "
                           "or an organization API key (X-API-Key).",
                "fix": (f"Log in through the OAuth flow described at {settings.premium_metadata_url}, "
                        "or send your organization's API key.") if premium else
                       (f"Refresh the token, send none for anonymous use, or connect to "
                        f"{settings.premium_url} to log in."),
            }, {"WWW-Authenticate": www_authenticate(caller.failure, premium=premium)})
            return

        if scope.get("method") == "GET":
            # Stateless: there is no session, so a standalone SSE stream (GET) could never
            # carry a message. The SDK would hold it open anyway, one idle connection per
            # client; the spec allows 405 instead, and clients then use POST only.
            await _send_json(send, 405, {
                "error": "method_not_allowed",
                "message": "This server is stateless and has no server-to-client stream; use POST.",
            }, {"Allow": "POST"})
            return

        if premium:
            # One MCP server: the transport is mounted at the public path.
            scope = dict(scope, path=self._public, raw_path=self._public.encode())
        state = scope.setdefault("state", {})
        state[STATE_CALLER] = caller
        state[STATE_CLIENT_IP] = ip
        state[STATE_USER_AGENT] = headers.get("user-agent", "")
        state[STATE_ENDPOINT] = "premium" if premium else "public"
        await self.app(scope, receive, send)


def caller_from_request(request: Any) -> tuple[AuthContext | None, str, str]:
    """(caller, client IP, user agent) the middleware stored for this HTTP request."""
    scope = getattr(request, "scope", None)
    state = scope.get("state", {}) if isinstance(scope, dict) else {}
    return state.get(STATE_CALLER), str(state.get(STATE_CLIENT_IP, "")), str(state.get(STATE_USER_AGENT, ""))
