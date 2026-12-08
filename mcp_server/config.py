"""MCP server configuration from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlparse

from dotenv import load_dotenv

load_dotenv()


def _flag(name: str, default: str) -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class McpSettings:
    frost_base_url: str = os.getenv(
        "FROST_BASE_URL", "http://localhost:8080/FROST-Server/v1.1"
    )
    frost_auth_username: str = os.getenv("FROST_AUTH_USERNAME", "")
    frost_auth_password: str = os.getenv("FROST_AUTH_PASSWORD", "")
    # Read timeout for one upstream HTTP request (FROST or Supabase).
    frost_timeout_seconds: float = float(
        os.getenv("MCP_REQUEST_TIMEOUT_SECONDS", "30")
    )
    # Budget for one source inside a fan-out (freshness, list_sources): a slow source is
    # reported as such instead of holding up the whole answer.
    source_timeout_seconds: float = float(os.getenv("MCP_SOURCE_TIMEOUT_SECONDS", "5"))
    # Budget for one tools/call from start to finish, upstream calls included.
    tool_timeout_seconds: float = float(os.getenv("MCP_TOOL_TIMEOUT_SECONDS", "25"))
    # A source's own breaker (list_sources / get_data_freshness): opened by this many
    # consecutive slow or failed queries for that source, for this long.
    source_breaker_threshold: int = int(os.getenv("MCP_SOURCE_BREAKER_THRESHOLD", "3"))
    source_breaker_cooldown_seconds: float = float(os.getenv("MCP_SOURCE_BREAKER_COOLDOWN_SECONDS", "120"))
    # In-process caches (0 turns one off). Catalog: BGI catalog reads from Supabase.
    # Sources: list_sources counts. Freshness: get_data_freshness (statuses are by the
    # hour, so a minute old is fine). A result with an unreachable source is kept for
    # cache_partial_seconds only, so a recovered source shows up soon.
    cache_catalog_seconds: float = float(os.getenv("MCP_CACHE_CATALOG_SECONDS", "600"))
    cache_sources_seconds: float = float(os.getenv("MCP_CACHE_SOURCES_SECONDS", "300"))
    cache_freshness_seconds: float = float(os.getenv("MCP_CACHE_FRESHNESS_SECONDS", "60"))
    cache_partial_seconds: float = float(os.getenv("MCP_CACHE_PARTIAL_SECONDS", "15"))
    # Direct connection to the FROST PostgreSQL database for server-side
    # queries that bypass the STA HTTP API. On the FROST server itself,
    # use localhost: postgresql://sensorthings:pass@localhost:5432/sensorthings

    rate_limit_rpm: int = int(os.getenv("MCP_RATE_LIMIT_RPM", "100"))
    # Callers without a login (anonymous use of /mcp), per IP; 0 falls back to
    # MCP_RATE_LIMIT_RPM. Below the login limit, but not low: government users sit behind
    # shared office IPs, so one IP can be a whole municipality. MCP_RATE_LIMIT_RPM=0 still
    # turns every limit off.
    rate_limit_anonymous_rpm: int = int(os.getenv("MCP_RATE_LIMIT_ANONYMOUS_RPM", "120"))
    rate_limit_authenticated_rpm: int = int(
        os.getenv("MCP_RATE_LIMIT_AUTHENTICATED_RPM", "500")
    )
    # Behind Caddy the client address is the last X-Forwarded-For entry (the hop Caddy
    # saw). Only trust that header when a proxy we run sets it; otherwise anyone could
    # pick their own rate-limit bucket.
    trust_forwarded_for: bool = _flag("MCP_TRUST_FORWARDED_FOR", "false")
    circuit_breaker_threshold: int = int(
        os.getenv("MCP_CIRCUIT_BREAKER_THRESHOLD", "5")
    )
    circuit_breaker_cooldown_seconds: float = float(
        os.getenv("MCP_CIRCUIT_BREAKER_COOLDOWN_SECONDS", "300")
    )

    # -- Login ---------------------------------------------------------------
    # Two endpoints, one MCP server behind them (decided on #52, 2026-12-07):
    # - /mcp: anonymous use allowed (free tools). A token or API key is optional and
    #   unlocks what its account has. Only a token that is present and invalid or
    #   expired gets 401, so a client can refresh it. No protected resource metadata.
    # - MCP_PREMIUM_PATH (/mcp/premium): a login is required. Without a valid one: 401 +
    #   WWW-Authenticate pointing at its protected resource metadata, which is how
    #   claude.ai starts OAuth. Free accounts can log in there too.
    # The resource identifier of /mcp; the premium URL is the same origin + MCP_PREMIUM_PATH.
    resource_url: str = os.getenv("MCP_RESOURCE_URL", "https://mcp.geo-insights.nl/mcp")
    premium_path: str = os.getenv("MCP_PREMIUM_PATH", "/mcp/premium")
    supabase_project_url: str = os.getenv(
        "SUPABASE_URL", "https://upjxsqjnrnamsexrlkqx.supabase.co"
    )
    # This server is its own OAuth 2.1 authorization server (#54): the issuer in its
    # metadata. Empty: the origin of MCP_RESOURCE_URL (https://mcp.geo-insights.nl).
    oauth_issuer_env: str = os.getenv("MCP_OAUTH_ISSUER", "")
    # Its store: clients, grants, codes and tokens (as hashes). On the mcp_data volume.
    oauth_db_path: str = os.getenv("MCP_OAUTH_DB", "/app/data/oauth.sqlite3")
    jwks_url_env: str = os.getenv("MCP_JWKS_URL", "")
    # "aud" values of Supabase session tokens, comma-separated. Accepted only by the web
    # pages that act for a signed-in user (the consent decision, /checkout), never as a
    # login on the MCP endpoints.
    session_audiences_env: str = os.getenv("MCP_SESSION_AUDIENCE", "authenticated")
    # Legacy symmetric signing secret. Empty: only asymmetric keys from the JWKS.
    # Whoever holds it can sign ANY token of the project, service_role included, so while
    # it is set this host and its environment are as critical as the Supabase project
    # itself. Plan: Supabase asymmetric signing keys, then unset it (docs/MCP_RELEASE_NOTES.md).
    supabase_jwt_secret: str = os.getenv("SUPABASE_JWT_SECRET", "")
    supabase_anon_key: str = os.getenv("SUPABASE_ANON_KEY", "")
    supabase_service_role_key: str = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")

    # Local development login, never for production. Signs the test tokens that
    # scripts/mcp_dev_token.py mints. Empty (the default): off. The server refuses to start
    # with it set unless MCP_RESOURCE_URL is on localhost, and a dev token counts only on a
    # request from this machine (mcp_server.auth, "Local development login").
    dev_auth_secret: str = os.getenv("MCP_DEV_AUTH_SECRET", "")

    # Premium tool gating (true: premium tools need mcp:tools:premium or an API Pro key)
    premium_gating_enabled: bool = _flag("MCP_PREMIUM_GATING", "true")
    # Map MCP App on get_latest_readings (readings on a PDOK base map in hosts that support
    # MCP Apps). Built and tested, off until it is decided to ship it.
    map_app_enabled: bool = _flag("MCP_MAP_APP_ENABLED", "false")

    # Stripe (optional — empty keys disable payment endpoints)
    stripe_secret_key: str = os.getenv("STRIPE_SECRET_KEY", "")
    stripe_webhook_secret: str = os.getenv("STRIPE_WEBHOOK_SECRET", "")
    stripe_price_id: str = os.getenv("STRIPE_PRICE_ID", "")
    stripe_success_url: str = os.getenv(
        "STRIPE_SUCCESS_URL", "https://mcp.geo-insights.nl/payment/success"
    )
    stripe_cancel_url: str = os.getenv(
        "STRIPE_CANCEL_URL", "https://mcp.geo-insights.nl/pricing"
    )

    port: int = int(os.getenv("MCP_PORT", "8030"))

    @property
    def oauth_issuer(self) -> str:
        """This server as authorization server."""
        u = urlparse(self.resource_url)
        return (self.oauth_issuer_env or f"{u.scheme}://{u.netloc}").rstrip("/")

    @property
    def supabase_issuer(self) -> str:
        """Supabase Auth: the "iss" of session tokens."""
        return f"{self.supabase_project_url.rstrip('/')}/auth/v1"

    @property
    def jwks_url(self) -> str:
        return self.jwks_url_env or f"{self.supabase_issuer}/.well-known/jwks.json"

    @property
    def session_audiences(self) -> list[str]:
        return [a.strip() for a in self.session_audiences_env.split(",") if a.strip()]

    @property
    def public_mcp_path(self) -> str:
        return urlparse(self.resource_url).path or "/mcp"

    @property
    def premium_url(self) -> str:
        """The endpoint that always requires a login (its RFC 9728 "resource")."""
        u = urlparse(self.resource_url)
        return f"{u.scheme}://{u.netloc}{self.premium_path}"

    @property
    def premium_metadata_path(self) -> str:
        """RFC 9728 section 3.1: /.well-known/oauth-protected-resource + the resource path."""
        return f"/.well-known/oauth-protected-resource{self.premium_path}"

    @property
    def premium_metadata_url(self) -> str:
        u = urlparse(self.resource_url)
        return f"{u.scheme}://{u.netloc}{self.premium_metadata_path}"


settings = McpSettings()
