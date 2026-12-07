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
    # Direct connection to the FROST PostgreSQL database for server-side
    # queries that bypass the STA HTTP API. On the FROST server itself,
    # use localhost: postgresql://sensorthings:pass@localhost:5432/sensorthings
    frost_db_url: str = os.getenv("FROST_DB_URL", "")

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

    # Premium tool gating (true: premium tools need mcp:tools:premium or an API Pro key)
    premium_gating_enabled: bool = _flag("MCP_PREMIUM_GATING", "true")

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
