"""The MCP server as its own OAuth 2.1 authorization server (#54, part of #50).

Why: a token from Supabase's OAuth server is a key to the user's whole account, and
Supabase's Auth API accepts it, so a client the user clicked Allow for could change their
password. Here the MCP server issues its own tokens. They are random strings that only this
server knows (``oauth_store``), so no other service accepts them. Supabase is only how the
user proves who they are, once, on the consent page.

The protocol (metadata, /authorize, /token, /register, /revoke, PKCE, error responses) is the
mcp SDK's (``mcp.server.auth``). This module adds:

- ``GeoInsightsOAuthProvider``: storage, the registration rules, our consent step, codes and
  tokens with rotation and replay detection;
- the consent endpoints (``/oauth/consent/request``, ``/oauth/consent/decision``); the page
  itself is ``mcp_server.consent_page``;
- ``OAuthTokenVerifier``: the resource side, our token -> the caller, with premium looked up
  per request by ``UserScopeLookup`` (our tokens carry no app_metadata);
- ``RegistrationLimit``: at most ``per_hour`` registrations per IP.
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import secrets
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

import httpx
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    IdentityAssertionParams,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.routes import create_auth_routes
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl, AnyUrl
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from mcp_server.auth import (
    FAIL_UNAVAILABLE,
    INVALID,
    SCOPE_FREE,
    SCOPE_PREMIUM,
    AuthContext,
    JwtVerifier,
    extract_bearer,
)
from mcp_server.config import settings
from mcp_server.middleware import client_ip
from mcp_server.oauth_store import OAuthStore

logger = logging.getLogger(__name__)

# Lifetimes, seconds.
# Long enough for a new user to sign up and confirm their email in between (10 min was not, 2026-12-08).
PENDING_TTL = 1800
CODE_TTL = 300
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 86_400
PURGE_INTERVAL = 3600

# Our tokens start with these, so the resource side can tell them from a JWT without a lookup.
ACCESS_PREFIX = "gimcp_at_"
REFRESH_PREFIX = "gimcp_rt_"

MAX_CLIENTS = 5000
MAX_REDIRECT_URIS = 10
MAX_CLIENT_NAME = 100
REGISTRATIONS_PER_HOUR = 10

DEFAULT_SCOPES = [SCOPE_FREE, SCOPE_PREMIUM]
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{32,64}$")
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")

# The IP of the /register request being handled (set by RegistrationLimit).
_REGISTRATION_IP: contextvars.ContextVar[str] = contextvars.ContextVar("registration_ip", default="")


# -- Redirect URIs ---------------------------------------------------------------------

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_FORBIDDEN_SCHEMES = frozenset({"javascript", "data", "vbscript", "file", "blob", "about", "ws", "wss", "ftp"})
_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]*$")


def redirect_uri_problem(uri: str) -> str | None:
    """Why ``uri`` may not be a redirect URI, or None when it may.

    Allowed: https on any host; http only on this computer (127.0.0.1, [::1], localhost),
    which native apps listen on; a private-use scheme such as cursor:// or vscode://."""
    p = urlparse(uri)
    scheme = p.scheme.lower()
    if not scheme or not _SCHEME_RE.match(scheme):
        return "has no valid scheme"
    if p.fragment:
        return "has a fragment"
    if scheme in _FORBIDDEN_SCHEMES:
        return f"uses {scheme}:"
    if scheme == "https":
        return None if p.hostname else "has no host"
    if scheme == "http":
        return None if (p.hostname or "") in _LOOPBACK_HOSTS else "uses http: on a host other than this computer"
    return None


def redirect_matches(registered: str, requested: str) -> bool:
    """Exact match, except that a loopback http redirect matches on any port (RFC 8252 7.3)."""
    if registered == requested:
        return True
    r, q = urlparse(registered), urlparse(requested)
    if r.scheme == q.scheme == "http" and (r.hostname or "") in _LOOPBACK_HOSTS and r.hostname == q.hostname:
        return (r.path or "/") == (q.path or "/") and r.query == q.query
    return False


class RegisteredClient(OAuthClientInformationFull):
    """A client as stored, with our redirect and scope rules."""

    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        if redirect_uri is not None and self.redirect_uris:
            if any(redirect_matches(str(r), str(redirect_uri)) for r in self.redirect_uris):
                return redirect_uri
            raise InvalidRedirectUriError(f"Redirect URI '{redirect_uri}' not registered for client")
        return super().validate_redirect_uri(redirect_uri)

    def validate_scope(self, requested_scope: str | None) -> list[str] | None:
        # Scopes are labels here: what a caller may use comes from their account
        # (app_metadata.mcp_scopes), never from what a client asks for. So any request is
        # accepted and narrowed to the scopes this server knows.
        if requested_scope is None:
            return None
        known = [s for s in requested_scope.split() if s in DEFAULT_SCOPES]
        return known or list(DEFAULT_SCOPES)


# -- Codes and tokens as stored --------------------------------------------------------


class GrantCode(AuthorizationCode):
    grant_id: str


class GrantRefreshToken(RefreshToken):
    grant_id: str


class GrantAccessToken(AccessToken):
    grant_id: str


def _clean_name(name: str | None) -> str | None:
    if name is None:
        return None
    cleaned = _CONTROL_RE.sub("", name).strip()[:MAX_CLIENT_NAME]
    return cleaned or None


class GeoInsightsOAuthProvider:
    """``OAuthAuthorizationServerProvider`` of the mcp SDK, on ``OAuthStore``."""

    def __init__(self, store: OAuthStore, *, issuer: str, resources: set[str],
                 max_clients: int = MAX_CLIENTS) -> None:
        self.store = store
        self.issuer = issuer.rstrip("/")
        self.resources = {r.rstrip("/") for r in resources}
        self.max_clients = max_clients
        self._last_purge = 0

    def _maybe_purge(self) -> None:
        now = self.store.now()
        if now - self._last_purge >= PURGE_INTERVAL:
            self._last_purge = now
            self.store.purge()

    def resource_allowed(self, resource: str | None) -> bool:
        return resource is None or resource.rstrip("/") in self.resources

    # -- clients ---------------------------------------------------------------------

    async def get_client(self, client_id: str) -> RegisteredClient | None:
        info = self.store.get_client(client_id)
        return RegisteredClient.model_validate_json(info) if info else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in client_info.redirect_uris or []]
        if not uris or len(uris) > MAX_REDIRECT_URIS:
            raise RegistrationError("invalid_client_metadata", f"Register 1 to {MAX_REDIRECT_URIS} redirect_uris.")
        for uri in uris:
            problem = redirect_uri_problem(uri)
            if problem:
                raise RegistrationError("invalid_redirect_uri", f"The redirect URI {uri} {problem}.")
        self._maybe_purge()
        if self.store.count_clients() >= self.max_clients:
            logger.warning("OAuth client registration refused: %d clients registered", self.max_clients)
            raise RegistrationError("invalid_client_metadata", "Registration is closed for now. Try again later.")
        client_info.client_name = _clean_name(client_info.client_name)
        self.store.add_client(client_info.client_id, client_info.model_dump_json(), _REGISTRATION_IP.get())
        logger.info("OAuth client registered: %s", client_info.client_id)

    # -- authorization -----------------------------------------------------------------

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if not self.resource_allowed(params.resource):
            raise AuthorizeError("invalid_target", "This server issues tokens for its own MCP endpoints only.")
        self._maybe_purge()
        request_id = secrets.token_urlsafe(32)
        self.store.add_pending(request_id, client.client_id, params.model_dump_json(), PENDING_TTL)
        return f"{self.issuer}/oauth/consent?request={request_id}"

    async def pending_details(self, request_id: str) -> dict[str, Any] | None:
        """What the consent page shows: who asks, where the user goes back to, what for."""
        pending = self.store.get_pending(request_id)
        if pending is None:
            return None
        client = await self.get_client(pending[0])
        if client is None:
            return None
        params = AuthorizationParams.model_validate_json(pending[1])
        redirect = str(params.redirect_uri)
        return {
            "client_name": client.client_name or "An unnamed app",
            "verified": False,
            "redirect_uri": redirect,
            "redirect_host": urlparse(redirect).netloc or urlparse(redirect).scheme + ":",
            "scopes": params.scopes or list(DEFAULT_SCOPES),
        }

    async def decide(self, request_id: str, subject: str, allow: bool) -> str | None:
        """The URL to send the user back to, or None for an unknown or expired request."""
        pending = self.store.take_pending(request_id)
        if pending is None:
            return None
        client_id, raw = pending
        params = AuthorizationParams.model_validate_json(raw)
        redirect = str(params.redirect_uri)
        if not allow:
            return construct_redirect_uri(redirect, error="access_denied",
                                          error_description="The user did not allow access", state=params.state)
        grant_id = secrets.token_urlsafe(16)
        self.store.add_grant(grant_id, client_id, subject)
        code = secrets.token_urlsafe(32)
        data = GrantCode(
            code="", scopes=params.scopes or list(DEFAULT_SCOPES), expires_at=self.store.now() + CODE_TTL,
            client_id=client_id, code_challenge=params.code_challenge, redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource, subject=subject, grant_id=grant_id,
        )
        self.store.add_secret("code", code, grant_id, data.model_dump_json(exclude={"code"}), CODE_TTL)
        logger.info("OAuth grant %s: user %s allowed client %s", grant_id[:6], subject, client_id)
        return construct_redirect_uri(redirect, code=code, state=params.state)

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str) -> GrantCode | None:
        stored = self.store.get_secret("code", authorization_code)
        if stored is None:
            return None
        if stored.used or not stored.grant_active:
            # A code used twice: whoever holds the first tokens may not be the user.
            self.store.revoke_grant(stored.grant_id)
            logger.warning("OAuth code replayed: grant %s revoked", stored.grant_id[:6])
            return None
        code = GrantCode.model_validate({**json.loads(stored.data), "code": authorization_code})
        return code if code.client_id == client.client_id else None

    async def exchange_authorization_code(self, client: OAuthClientInformationFull, authorization_code: GrantCode) -> OAuthToken:
        if not self.store.mark_used("code", authorization_code.code):
            self.store.revoke_grant(authorization_code.grant_id)
            raise TokenError("invalid_grant", "The authorization code was already used.")
        if not self.resource_allowed(authorization_code.resource):
            raise TokenError("invalid_target", "Unknown resource.")
        self.store.touch_client(client.client_id)
        return self._issue(client.client_id, authorization_code.grant_id, authorization_code.subject or "",
                           authorization_code.scopes, authorization_code.resource)

    def _issue(self, client_id: str, grant_id: str, subject: str, scopes: list[str], resource: str | None) -> OAuthToken:
        access = ACCESS_PREFIX + secrets.token_urlsafe(32)
        refresh = REFRESH_PREFIX + secrets.token_urlsafe(32)
        now = self.store.now()
        a = GrantAccessToken(token="", expires_at=now + ACCESS_TTL, client_id=client_id, scopes=scopes,
                             resource=resource, subject=subject, grant_id=grant_id)
        r = GrantRefreshToken(token="", expires_at=now + REFRESH_TTL, client_id=client_id, scopes=scopes,
                              resource=resource, subject=subject, grant_id=grant_id)
        self.store.add_secret("access", access, grant_id, a.model_dump_json(exclude={"token"}), ACCESS_TTL)
        self.store.add_secret("refresh", refresh, grant_id, r.model_dump_json(exclude={"token"}), REFRESH_TTL)
        return OAuthToken(access_token=access, expires_in=ACCESS_TTL, refresh_token=refresh, scope=" ".join(scopes))

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> GrantRefreshToken | None:
        if not refresh_token.startswith(REFRESH_PREFIX):
            return None
        stored = self.store.get_secret("refresh", refresh_token)
        if stored is None:
            return None
        if stored.used:
            # Rotation: a refresh token works once. A second use means two parties hold it.
            self.store.revoke_grant(stored.grant_id)
            logger.warning("OAuth refresh token replayed: grant %s revoked", stored.grant_id[:6])
            return None
        if not stored.grant_active or stored.expires_at <= self.store.now():
            return None
        token = GrantRefreshToken.model_validate({**json.loads(stored.data), "token": refresh_token})
        return token if token.client_id == client.client_id else None

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: GrantRefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        if not self.store.mark_used("refresh", refresh_token.token):
            self.store.revoke_grant(refresh_token.grant_id)
            raise TokenError("invalid_grant", "The refresh token was already used.")
        self.store.touch_client(client.client_id)
        return self._issue(client.client_id, refresh_token.grant_id, refresh_token.subject or "",
                           scopes or refresh_token.scopes, refresh_token.resource)

    async def load_access_token(self, token: str) -> GrantAccessToken | None:
        if not token.startswith(ACCESS_PREFIX):
            return None
        stored = self.store.get_secret("access", token)
        if stored is None or not stored.grant_active or stored.expires_at <= self.store.now():
            return None
        return GrantAccessToken.model_validate({**json.loads(stored.data), "token": token})

    async def revoke_token(self, token: GrantAccessToken | GrantRefreshToken) -> None:
        # Revoking either token ends the whole grant: what the user allowed is gone.
        self.store.revoke_grant(token.grant_id)

    async def exchange_identity_assertion(self, client: OAuthClientInformationFull,
                                          params: IdentityAssertionParams) -> OAuthToken:
        raise TokenError("unsupported_grant_type", "Identity assertions are not supported.")


# -- Premium per request ----------------------------------------------------------------


class UserGone(Exception):
    """The Supabase user behind a token no longer exists."""


class UserScopeLookup:
    """User id -> the user's ``app_metadata.mcp_scopes``, through Supabase's Admin API.

    Our tokens carry no app_metadata, so premium is read here, per request, cached for
    ``ttl`` seconds: a purchase or cancellation counts within a minute. ``None`` means it
    could not be checked now (premium tools then say so; free tools keep working).
    """

    def __init__(self, url: str = settings.supabase_project_url, service_key: str = settings.supabase_service_role_key,
                 *, ttl: float = 60.0, max_entries: int = 10_000, transport: httpx.AsyncBaseTransport | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.enabled = bool(service_key)
        self._client = httpx.AsyncClient(
            base_url=f"{url.rstrip('/')}/auth/v1",
            headers={"apikey": service_key, "Authorization": f"Bearer {service_key}"},
            timeout=httpx.Timeout(5.0), transport=transport)
        self._ttl = ttl
        self._max = max_entries
        self._clock = clock
        self._cache: OrderedDict[str, tuple[float, frozenset[str]]] = OrderedDict()

    async def lookup(self, user_id: str) -> frozenset[str] | None:
        if not self.enabled or not _UUID_RE.match(user_id):
            return None
        hit = self._cache.get(user_id)
        if hit is not None and hit[0] > self._clock():
            return hit[1]
        try:
            resp = await self._client.get(f"/admin/users/{user_id}")
            if resp.status_code == 404:
                raise UserGone(user_id)
            resp.raise_for_status()
            app_metadata = resp.json().get("app_metadata") or {}
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            logger.warning("Premium lookup failed: %s", type(exc).__name__)
            return None
        raw = app_metadata.get("mcp_scopes") if isinstance(app_metadata, dict) else None
        scopes = frozenset(s for s in raw if s in DEFAULT_SCOPES) if isinstance(raw, list) else frozenset()
        self._cache[user_id] = (self._clock() + self._ttl, scopes)
        self._cache.move_to_end(user_id)
        while len(self._cache) > self._max:
            self._cache.popitem(last=False)
        return scopes

    async def aclose(self) -> None:
        await self._client.aclose()


class OAuthTokenVerifier:
    """Our access token -> the caller. The resource side of this module."""

    def __init__(self, provider: GeoInsightsOAuthProvider, scopes: UserScopeLookup) -> None:
        self.provider = provider
        self.scopes = scopes

    @staticmethod
    def is_ours(token: str) -> bool:
        return token.startswith(ACCESS_PREFIX)

    async def verify(self, token: str) -> AuthContext:
        access = await self.provider.load_access_token(token)
        if access is None or not access.subject or not self.provider.resource_allowed(access.resource):
            return INVALID
        try:
            scopes = await self.scopes.lookup(access.subject)
        except UserGone:
            self.provider.store.revoke_grant(access.grant_id)
            return INVALID
        return AuthContext(
            authenticated=True, user_id=access.subject, role="oauth",
            scopes=frozenset({SCOPE_FREE} | (scopes or frozenset())),
            auth_method="oauth", client_id=access.client_id, failure=None,
            entitlement_unknown=scopes is None,
        )


# -- Registration limit -------------------------------------------------------------------


class RegistrationLimit:
    """ASGI wrapper of /register: at most ``per_hour`` registrations per IP."""

    def __init__(self, app: ASGIApp, store: OAuthStore, per_hour: int = REGISTRATIONS_PER_HOUR) -> None:
        self.app = app
        self.store = store
        self.per_hour = per_hour

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return
        ip = client_ip(scope, Headers(scope=scope))
        if self.store.count_registrations(ip, self.store.now() - 3600) >= self.per_hour:
            await JSONResponse({"error": "too_many_requests",
                                "error_description": "Too many registrations from this address. Try again later."},
                               status_code=429, headers={"Retry-After": "3600"})(scope, receive, send)
            return
        token = _REGISTRATION_IP.set(ip)
        try:
            await self.app(scope, receive, send)
        finally:
            _REGISTRATION_IP.reset(token)


# -- Consent endpoints ---------------------------------------------------------------------

_NO_STORE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


def _error(status: int, error: str, message: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"error": error, "message": message}, status_code=status, headers={**_NO_STORE, **(headers or {})})


async def consent_request_endpoint(request: Request) -> JSONResponse:
    """GET /oauth/consent/request?id=...: what the consent page shows."""
    provider: GeoInsightsOAuthProvider = request.app.state.oauth_provider
    request_id = request.query_params.get("id", "")
    details = await provider.pending_details(request_id) if REQUEST_ID_RE.match(request_id) else None
    if details is None:
        return _error(400, "unknown_request", "This sign-in request is unknown or has expired. Start again from your app.")
    return JSONResponse(details, headers=_NO_STORE)


async def consent_decision_endpoint(request: Request) -> JSONResponse:
    """POST /oauth/consent/decision {"request": id, "decision": "allow"|"deny"} with the user's
    Supabase session token as ``Authorization: Bearer``. Answers {"redirect": url}.

    The session token proves who the user is and is used for nothing else: it is checked
    here and never stored or passed on. It comes in a header, not a cookie, so another
    site cannot make the browser send it."""
    provider: GeoInsightsOAuthProvider = request.app.state.oauth_provider
    verifier: JwtVerifier = request.app.state.session_verifier
    token = extract_bearer(request.headers.get("authorization", ""))
    if token is None:
        return _error(401, "login_required", "Sign in first.")
    caller = await verifier.verify(token)
    if caller.failure == FAIL_UNAVAILABLE:
        return _error(503, "auth_unavailable", "Your sign-in could not be checked right now. Try again shortly.",
                      {"Retry-After": "30"})
    if caller.auth_method != "session" or not caller.user_id:
        return _error(401, "invalid_token", "Your sign-in has expired. Sign in again.")
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return _error(400, "invalid_request", "Send a JSON object.")
    request_id, decision = body.get("request"), body.get("decision")
    if not isinstance(request_id, str) or not REQUEST_ID_RE.match(request_id) or decision not in ("allow", "deny"):
        return _error(400, "invalid_request", "Send the request id and a decision, allow or deny.")
    redirect = await provider.decide(request_id, caller.user_id, decision == "allow")
    if redirect is None:
        return _error(400, "unknown_request", "This sign-in request is unknown or has expired. Start again from your app.")
    return JSONResponse({"redirect": redirect}, headers=_NO_STORE)


def oauth_routes(provider: GeoInsightsOAuthProvider) -> list[Route]:
    """The authorization server's routes: the SDK's, with /register rate-limited, plus ours."""
    issuer = AnyHttpUrl(provider.issuer)
    routes = create_auth_routes(
        provider,
        issuer_url=issuer,
        service_documentation_url=AnyHttpUrl(f"{provider.issuer}/pricing"),
        client_registration_options=ClientRegistrationOptions(enabled=True, default_scopes=list(DEFAULT_SCOPES)),
        revocation_options=RevocationOptions(enabled=True),
    )
    wrapped: list[Route] = []
    for route in routes:
        if route.path == "/register":
            route = Route("/register", endpoint=RegistrationLimit(route.app, provider.store), methods=route.methods)
        wrapped.append(route)
    wrapped.append(Route("/oauth/consent/request", consent_request_endpoint, methods=["GET"]))
    wrapped.append(Route("/oauth/consent/decision", consent_decision_endpoint, methods=["POST"]))
    return wrapped
