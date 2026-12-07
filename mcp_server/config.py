"""MCP server configuration from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass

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
    # /mcp requires a login (OAuth access token from Supabase, or an organization API
    # key). Without one: 401 + WWW-Authenticate pointing at the protected-resource
    # metadata, so OAuth clients (claude.ai) start the login. Off only for local runs.
    require_auth: bool = _flag("MCP_REQUIRE_AUTH", "true")
    # The resource identifier clients connect to (RFC 9728 "resource"): the /mcp URL.
    resource_url: str = os.getenv("MCP_RESOURCE_URL", "https://mcp.geo-insights.nl/mcp")
    supabase_project_url: str = os.getenv(
        "SUPABASE_URL", "https://upjxsqjnrnamsexrlkqx.supabase.co"
    )
    # Token issuer (the "iss" claim) and authorization server. Empty: Supabase Auth of
    # SUPABASE_URL, i.e. <SUPABASE_URL>/auth/v1.
    oauth_issuer_env: str = os.getenv("MCP_OAUTH_ISSUER", "")
    jwks_url_env: str = os.getenv("MCP_JWKS_URL", "")
    # Accepted "aud" values, comma-separated. Supabase access tokens carry
    # "authenticated"; check what its OAuth server puts there before going live.
    jwt_audiences_env: str = os.getenv("MCP_JWT_AUDIENCE", "authenticated")
    # Legacy symmetric signing secret. Empty: only asymmetric keys from the JWKS.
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
        return (self.oauth_issuer_env or f"{self.supabase_project_url.rstrip('/')}/auth/v1").rstrip("/")

    @property
    def jwks_url(self) -> str:
        return self.jwks_url_env or f"{self.oauth_issuer}/.well-known/jwks.json"

    @property
    def jwt_audiences(self) -> list[str]:
        return [a.strip() for a in self.jwt_audiences_env.split(",") if a.strip()]

    @property
    def resource_metadata_url(self) -> str:
        """RFC 9728 section 3.1: /.well-known/oauth-protected-resource + the resource path."""
        from urllib.parse import urlparse

        u = urlparse(self.resource_url)
        path = u.path if u.path != "/" else ""
        return f"{u.scheme}://{u.netloc}/.well-known/oauth-protected-resource{path}"


settings = McpSettings()
