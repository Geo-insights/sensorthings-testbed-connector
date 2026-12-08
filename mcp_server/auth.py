"""Who is calling: our OAuth access tokens, organization API keys, and (on web pages only)
Supabase session tokens.

Decisions (#52 review, 2026-12-07):

- **/mcp allows anonymous use** (the free tools). A login is optional there and unlocks
  what its account has; only credentials that are present and wrong get a 401. The
  premium endpoint (``settings.premium_path``) always requires a login and is where OAuth
  clients such as claude.ai log in (the middleware, ``mcp_server.middleware``).
- **Logins on the MCP endpoints.** ``X-API-Key: gi_...`` (an organization's platform API
  key), or ``Authorization: Bearer <token>`` with an access token this server issued as
  its own OAuth 2.1 authorization server (``mcp_server.oauth_server``, #54). Those tokens
  are random strings only this server knows, so no other service accepts them.
- **Supabase session tokens** (``aud: authenticated``, from the /auth page) are not a
  login on the MCP endpoints: they open the whole account, and since #54 nothing needs
  them there. ``JwtVerifier`` still checks them for the web pages that act for a signed-in
  user: the consent decision and /checkout. Validation is local: signature (asymmetric
  keys from Supabase's JWKS, or the legacy HS256 secret when configured), ``exp``, ``iss``
  (this project's Supabase Auth), ``aud`` and ``role``.
- **Tiers.** Every login has ``mcp:tools:free``. ``mcp:tools:premium`` comes only from the
  user's ``app_metadata.mcp_scopes`` (set by the Stripe webhook or an admin; users cannot
  write app_metadata) or from an API key whose organization has the API Pro (or
  Enterprise) plan. The token's own ``scope`` claim, which an OAuth client asks for, and
  ``user_metadata``, which the user can write, are never read.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import urlparse

import httpx
import jwt
from mcp.server.mcpserver.exceptions import ToolError

from mcp_server.config import settings

logger = logging.getLogger(__name__)

# Well-known scope names
SCOPE_FREE = "mcp:tools:free"
SCOPE_PREMIUM = "mcp:tools:premium"

# Why a request carries no usable login (None: it does).
FAIL_MISSING = "missing"  # no Authorization / X-API-Key at all
FAIL_INVALID = "invalid_token"  # credentials present but not valid
FAIL_UNAVAILABLE = "unavailable"  # could not be checked now (JWKS or Supabase unreachable)


@dataclass(frozen=True)
class AuthContext:
    """The caller: an account, an organization (API key), or nobody."""

    authenticated: bool = False
    user_id: str | None = None
    email: str | None = None
    role: str = "anon"
    scopes: frozenset[str] = field(default_factory=frozenset)
    # Set when the caller used an organization API key.
    org_id: str | None = None
    # "anon", "oauth" (our OAuth access token), "session" (Supabase session token, web
    # pages only), "api_key" or "dev" (local test token).
    auth_method: str = "anon"
    # OAuth client that obtained the token (claude.ai, ...), when the token names one.
    client_id: str | None = None
    failure: str | None = FAIL_MISSING
    # The login is valid but whether it has premium could not be checked now (Supabase
    # unreachable): free tools work, premium tools say "retry".
    entitlement_unknown: bool = False

    @property
    def auth_unavailable(self) -> bool:
        """The credentials could not be checked (not: they were wrong)."""
        return self.failure == FAIL_UNAVAILABLE

    @property
    def rate_limit_key(self) -> str | None:
        """Organization first, then user; None for a caller identified only by IP."""
        if self.org_id:
            return f"org:{self.org_id}"
        if self.user_id:
            return f"user:{self.user_id}"
        return None

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes


ANONYMOUS = AuthContext()
INVALID = AuthContext(failure=FAIL_INVALID)
UNAVAILABLE = AuthContext(failure=FAIL_UNAVAILABLE)


# -- Local development login (never in production) ---------------------------------
#
# While Supabase's OAuth server is off, a local run has no way to get a token. With
# MCP_DEV_AUTH_SECRET set, the server also accepts HS256 tokens that
# scripts/mcp_dev_token.py signs with that secret, under an issuer of their own. Locks:
#
# 1. ``check_dev_auth_config``: the server refuses to start when the secret is set and
#    MCP_RESOURCE_URL is not on localhost (production's is https://mcp.geo-insights.nl/mcp),
#    or when the secret is shorter than 32 characters.
# 2. ``is_local_request``: a dev token counts only on a request from a loopback address,
#    with a localhost Host header and no proxy headers. Behind Caddy that never holds.
# 3. Only the access middleware sees the client address, so every other path that checks
#    a token (/checkout, in-process calls) treats a dev token as invalid.
# 4. A dev token's audience is this server's resource URL (MCP_RESOURCE_URL), not the
#    "authenticated" every Supabase token carries: it is valid for this server only.
#
# The secret lives in your shell or an untracked .env; nothing in the repository holds one.

DEV_ISSUER = "urn:geo-insights:mcp:local-dev"
DEV_SECRET_MIN_LENGTH = 32
LOCAL_HOSTNAMES = frozenset({"localhost", "127.0.0.1", "::1"})
_LOOPBACK_CLIENTS = frozenset({"127.0.0.1", "::1"})
_PROXY_HEADERS = ("x-forwarded-for", "forwarded", "x-real-ip", "x-forwarded-host")


class DevAuthConfigError(RuntimeError):
    """MCP_DEV_AUTH_SECRET is set where the dev login must not run."""


def check_dev_auth_config(secret: str | None = None, resource_url: str | None = None) -> None:
    """Raise ``DevAuthConfigError`` when the dev login is on outside a local run."""
    secret = settings.dev_auth_secret if secret is None else secret
    resource_url = settings.resource_url if resource_url is None else resource_url
    if not secret:
        return
    host = urlparse(resource_url).hostname or ""
    if host not in LOCAL_HOSTNAMES:
        raise DevAuthConfigError(
            f"MCP_DEV_AUTH_SECRET is set, but MCP_RESOURCE_URL ({resource_url}) is not on localhost. "
            "The dev login is for local runs only: unset MCP_DEV_AUTH_SECRET."
        )
    if len(secret) < DEV_SECRET_MIN_LENGTH:
        raise DevAuthConfigError(
            f"MCP_DEV_AUTH_SECRET must be at least {DEV_SECRET_MIN_LENGTH} characters. "
            "Make one with: python scripts/mcp_dev_token.py --new-secret"
        )


def is_local_request(client_host: str | None, headers: Mapping[str, str]) -> bool:
    """True for a request from this machine, straight to the server (no proxy in between)."""
    if client_host not in _LOOPBACK_CLIENTS:
        return False
    if any(headers.get(h) for h in _PROXY_HEADERS):
        return False
    hostname = urlparse(f"//{headers.get('host', '')}").hostname or ""
    return hostname in LOCAL_HOSTNAMES


def _context_from_claims(payload: dict[str, Any], auth_method: str) -> AuthContext:
    # Scopes from app_metadata only: never the "scope" claim (the OAuth client asks for
    # that) and never user_metadata (the user can write that).
    app_metadata = payload.get("app_metadata") or {}
    raw_scopes = app_metadata.get("mcp_scopes") if isinstance(app_metadata, dict) else None
    scopes = {SCOPE_FREE}
    if isinstance(raw_scopes, list):
        scopes |= {s for s in raw_scopes if s in (SCOPE_FREE, SCOPE_PREMIUM)}
    return AuthContext(
        authenticated=True,
        user_id=str(payload["sub"]),
        email=payload.get("email"),
        role=str(payload.get("role", "authenticated")),
        scopes=frozenset(scopes),
        auth_method=auth_method,
        client_id=payload.get("client_id"),
        failure=None,
    )


def require_scope(ctx: AuthContext, scope: str) -> None:
    """Raise a ToolError that tells the caller how to get ``scope`` if they lack it."""
    if ctx.has_scope(scope):
        return
    if ctx.auth_unavailable or ctx.entitlement_unknown:
        raise ToolError(json.dumps({
            "error": "auth_unavailable",
            "message": "Your login could not be checked right now.",
            "fix": "Retry in a moment.",
            "retryable": True,
            "retry_after_seconds": 30,
        }))
    pricing = f"{settings.oauth_issuer.rstrip('/')}/pricing"
    link: dict[str, str]
    # The fix names only what this caller can do: a connector such as claude.ai cannot send
    # an X-API-Key header, and a signed-in user gains nothing from logging in again.
    if ctx.authenticated and ctx.auth_method == "api_key":
        message = f"This tool needs the '{scope}' scope; your organization's plan does not include it."
        fix = (
            "Premium MCP tools come with your organization's API Pro plan. An organization admin can "
            "upgrade it in the organization settings (billing) on https://geo-insights.nl; the same API "
            "key in the X-API-Key header then gets the premium tools."
        )
        link = {}
    elif ctx.authenticated:
        message = f"This tool needs the '{scope}' scope; the account you are signed in with is on the free plan."
        fix = (
            f"Upgrade this account to premium at {pricing} (sign in there with the same account). "
            "Premium counts on this connection within a minute: no need to log in again or reconnect."
        )
        link = {"upgrade_url": pricing}
    else:
        message = f"This tool needs the '{scope}' scope, and this connection has no login."
        fix = (
            f"Connect to {settings.premium_url} instead: your MCP client then asks you to sign in with a "
            f"Geo-Insights account, and an account with a premium subscription ({pricing}) gets the "
            "premium tools there. Clients that can send headers can also use an organization API key "
            "(API Pro plan) in the X-API-Key header."
        )
        link = {"login_url": settings.premium_url}
    raise ToolError(json.dumps({
        "error": "premium_required",
        "message": message,
        "fix": fix,
        **link,
        "retryable": False,
        "authenticated": ctx.authenticated,
        "scopes": sorted(ctx.scopes),
        "required_scope": scope,
    }))


def extract_bearer(authorization: str) -> str | None:
    """The token from ``Authorization: Bearer <token>``; None if absent or another scheme."""
    if not authorization:
        return None
    parts = authorization.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        return None
    return parts[1].strip()


# -- Access tokens ---------------------------------------------------------------

ASYMMETRIC_ALGS = frozenset({"RS256", "RS384", "RS512", "PS256", "ES256", "ES384", "EdDSA"})
_LEEWAY_SECONDS = 30


def _unverified_issuer(token: str) -> str | None:
    try:
        iss = jwt.decode(token, options={"verify_signature": False}).get("iss")
    except jwt.PyJWTError:
        return None
    return iss if isinstance(iss, str) else None


class JwtVerifier:
    """Checks Supabase session tokens: signature, exp, iss, aud, role.

    A session token has one of ``audiences`` ("authenticated") and role ``authenticated``.
    Anything else, service_role and tokens of Supabase's OAuth server included, is invalid.
    Local dev tokens (see "Local development login") are checked here too.

    Asymmetric keys come from the issuer's JWKS, fetched with httpx (never blocking the
    event loop) and cached for ``jwks_ttl`` seconds. A token with an unknown ``kid``
    refreshes the cache at most once per ``refresh_interval`` seconds (key rotation),
    so made-up kids cannot turn every request into a JWKS fetch. HS256 is accepted only
    when the legacy secret is configured.
    """

    def __init__(
        self,
        *,
        issuer: str | None = None,
        jwks_url: str | None = None,
        audiences: list[str] | None = None,
        hs256_secret: str | None = None,
        dev_secret: str | None = None,
        dev_audience: str | None = None,
        jwks_ttl: float = 600.0,
        refresh_interval: float = 60.0,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.issuer = issuer if issuer is not None else settings.supabase_issuer
        self.jwks_url = jwks_url if jwks_url is not None else settings.jwks_url
        # Session token audiences ("authenticated"); empty: session tokens are refused.
        self.audiences = audiences if audiences is not None else settings.session_audiences
        self._hs256 = hs256_secret if hs256_secret is not None else settings.supabase_jwt_secret
        self._dev_secret = dev_secret if dev_secret is not None else settings.dev_auth_secret
        self._dev_audience = dev_audience if dev_audience is not None else settings.resource_url
        self._ttl = jwks_ttl
        self._refresh_interval = refresh_interval
        self._clock = clock
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(5.0), transport=transport)
        self._keys: dict[str, jwt.PyJWK] = {}
        self._fetched_at: float | None = None
        self._last_attempt: float | None = None

    async def _fetch_jwks(self) -> None:
        self._last_attempt = self._clock()
        resp = await self._client.get(self.jwks_url)
        resp.raise_for_status()
        keys: dict[str, jwt.PyJWK] = {}
        for raw in resp.json().get("keys", []):
            if raw.get("use", "sig") != "sig" or not raw.get("kid"):
                continue
            try:
                keys[str(raw["kid"])] = jwt.PyJWK(raw)
            except jwt.PyJWTError as exc:  # an algorithm we do not support: skip that key
                logger.warning("Skipping JWKS key %s: %s", raw.get("kid"), exc)
        self._keys = keys
        self._fetched_at = self._clock()

    async def _key_for(self, kid: str) -> jwt.PyJWK | None:
        """The key for ``kid``. Raises httpx errors when the JWKS cannot be fetched."""
        now = self._clock()
        stale = self._fetched_at is None or now - self._fetched_at > self._ttl
        if stale or (kid not in self._keys and (self._last_attempt is None or now - self._last_attempt > self._refresh_interval)):
            await self._fetch_jwks()
        return self._keys.get(kid)

    async def verify(self, token: str) -> AuthContext:
        """The caller this token proves, ``INVALID``, or ``UNAVAILABLE`` (JWKS unreachable)."""
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            return INVALID
        alg = header.get("alg")
        if alg == "HS256" and self._dev_secret and _unverified_issuer(token) == DEV_ISSUER:
            return self._verify_dev(token)
        key: Any
        if alg == "HS256":
            if not self._hs256:
                return INVALID
            key = self._hs256
        elif alg in ASYMMETRIC_ALGS:
            kid = header.get("kid")
            if not kid:
                return INVALID
            try:
                jwk = await self._key_for(str(kid))
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning("JWKS fetch failed: %s", type(exc).__name__)
                return UNAVAILABLE
            if jwk is None:
                return INVALID
            key = jwk.key
        else:
            return INVALID  # "none" and anything unexpected

        accepted = [a for a in self.audiences if a]
        if not accepted:
            return INVALID
        try:
            payload: dict[str, Any] = jwt.decode(
                token,
                key,
                algorithms=[alg],
                audience=accepted,
                issuer=self.issuer,
                leeway=_LEEWAY_SECONDS,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
        except jwt.PyJWTError as exc:
            logger.debug("Token rejected: %s", exc)
            return INVALID

        kind = self._kind(payload)
        if kind is None:
            return INVALID
        return _context_from_claims(payload, kind)

    def _kind(self, payload: dict[str, Any]) -> str | None:
        """"session", or None when aud and role do not belong together."""
        aud = payload.get("aud")
        auds = {aud} if isinstance(aud, str) else set(aud) if isinstance(aud, list) else set()
        if auds & set(self.audiences) and payload.get("role") == "authenticated":
            return "session"
        return None

    def _verify_dev(self, token: str) -> AuthContext:
        """A local test token (see "Local development login"). Where it counts is the caller's job."""
        try:
            payload: dict[str, Any] = jwt.decode(
                token,
                self._dev_secret,
                algorithms=["HS256"],
                audience=self._dev_audience,
                issuer=DEV_ISSUER,
                leeway=_LEEWAY_SECONDS,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
        except jwt.PyJWTError as exc:
            logger.debug("Dev token rejected: %s", exc)
            return INVALID
        return _context_from_claims(payload, "dev")

    async def aclose(self) -> None:
        await self._client.aclose()


# -- Organization API keys (option B) ----------------------------------------

API_KEY_HEADER = "x-api-key"
# Same format the platform issues: gi_<8 hex>_<secret>.
API_KEY_RE = re.compile(r"^gi_[0-9a-f]{8}_[A-Za-z0-9_-]{20,}$")
PREMIUM_TIERS = frozenset({"pro", "enterprise"})


class ApiKeyResolver:
    """Organization API key -> org -> that org's ``api`` plan, in one RPC.

    Calls ``bgi_catalog.resolve_mcp_access`` (platform migration 049; executable by
    service_role only), which wraps the platform's own rules: ``public.resolve_api_key``
    (keys stored as sha256, revocable, per organization) and the effective-tier rule
    (active or trialing, not expired; no row is free). The key never leaves this
    process: only its sha256 is sent.

    Results are cached for ``ttl`` seconds, unknown keys included, so a burst of calls
    (or of made-up keys) costs one lookup. A revoked key or a cancelled plan therefore
    takes up to ``ttl`` seconds to stop working. The cache is bounded, oldest first.
    Failures are not cached: the next call tries again.
    """

    def __init__(
        self,
        url: str = settings.supabase_project_url,
        service_key: str = settings.supabase_service_role_key,
        *,
        ttl: float = 60.0,
        max_entries: int = 10_000,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.enabled = bool(service_key)
        self._client = httpx.AsyncClient(
            base_url=f"{url.rstrip('/')}/rest/v1",
            # Named explicitly, although bgi_catalog is also the default profile.
            headers={"apikey": service_key, "Authorization": f"Bearer {service_key}",
                     "Accept": "application/json",
                     "Accept-Profile": "bgi_catalog", "Content-Profile": "bgi_catalog"},
            timeout=httpx.Timeout(5.0),
            transport=transport,
        )
        self._ttl = ttl
        self._max = max_entries
        self._clock = clock
        self._cache: OrderedDict[str, tuple[float, AuthContext]] = OrderedDict()

    def _remember(self, key_hash: str, ctx: AuthContext) -> AuthContext:
        self._cache[key_hash] = (self._clock() + self._ttl, ctx)
        self._cache.move_to_end(key_hash)
        while len(self._cache) > self._max:
            self._cache.popitem(last=False)
        return ctx

    async def resolve(self, raw_key: str) -> AuthContext:
        """The organization behind ``raw_key``, ``INVALID``, or ``UNAVAILABLE``."""
        raw_key = raw_key.strip()
        if not self.enabled:
            return UNAVAILABLE if raw_key else INVALID
        if not API_KEY_RE.match(raw_key):
            return INVALID
        key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
        hit = self._cache.get(key_hash)
        if hit is not None and hit[0] > self._clock():
            return hit[1]
        try:
            resp = await self._client.post("/rpc/resolve_mcp_access", json={"p_key_hash": key_hash})
            resp.raise_for_status()
            rows = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("API key check failed: %s", type(exc).__name__)
            return UNAVAILABLE
        row = rows[0] if isinstance(rows, list) and rows else None
        if row is None or not row.get("org_id") or "read" not in (row.get("scopes") or []):
            return self._remember(key_hash, INVALID)
        premium = row.get("api_tier") in PREMIUM_TIERS
        return self._remember(key_hash, AuthContext(
            authenticated=True,
            role="api_key",
            org_id=str(row["org_id"]),
            auth_method="api_key",
            scopes=frozenset({SCOPE_FREE, SCOPE_PREMIUM} if premium else {SCOPE_FREE}),
            failure=None,
        ))

    async def aclose(self) -> None:
        await self._client.aclose()


class OAuthVerifier(Protocol):
    """``mcp_server.oauth_server.OAuthTokenVerifier``, without importing it here."""

    def is_ours(self, token: str) -> bool: ...

    async def verify(self, token: str) -> AuthContext: ...


class Authenticator:
    """Headers -> caller on the MCP endpoints. An API key wins over a bearer token.

    A bearer token is ours (``oauth``) or a local dev token. A Supabase session token is
    refused here (see the module docstring); ``self.jwt`` still checks one for web pages."""

    def __init__(self, jwt_verifier: JwtVerifier | None = None, key_resolver: ApiKeyResolver | None = None,
                 oauth_verifier: OAuthVerifier | None = None) -> None:
        self.jwt = jwt_verifier or JwtVerifier()
        self.keys = key_resolver or ApiKeyResolver()
        self.oauth = oauth_verifier

    async def authenticate(self, headers: Mapping[str, str] | None) -> AuthContext:
        if not headers:
            return ANONYMOUS
        key = headers.get(API_KEY_HEADER) or headers.get("X-API-Key")
        if key:
            return await self.keys.resolve(key)
        auth_header = headers.get("authorization") or headers.get("Authorization") or ""
        if not auth_header:
            return ANONYMOUS
        token = extract_bearer(auth_header)
        if token is None:
            return INVALID
        if self.oauth is not None and self.oauth.is_ours(token):
            return await self.oauth.verify(token)
        caller = await self.jwt.verify(token)
        return INVALID if caller.auth_method == "session" else caller
