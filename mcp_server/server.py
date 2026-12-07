"""MCP Server for Geo-Insights environmental data.

Streamable HTTP transport exposing 5 free tools + 2 resources that query the
FROST SensorThings API. Rate-limited and logged for analytics.
"""

from __future__ import annotations

import json
import logging
import time
from typing import NoReturn

import httpx
from mcp.server.caching import CacheHint
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.context import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.streamable_http import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mcp_server import catalog_tools
from mcp_server import tools as tool_impls
from mcp_server.apps import READ_ONLY_ANNOTATIONS, apps
from mcp_server.auth import SCOPE_PREMIUM, ApiKeyResolver, auth_from_request, require_scope
from mcp_server.catalog_schemas import (
    CompareResult,
    ContextSummary,
    MunicipalityResult,
    PolicyResult,
    RankResult,
    SearchMeasuresResult,
)
from mcp_server.config import settings
from mcp_server.consent_page import consent_page
from mcp_server.errors import classify_frost_error, classify_supabase_error
from mcp_server.freshness import freshness_endpoint
from mcp_server.frost_client import CircuitOpen, FrostReadClient
from mcp_server.middleware import request_logger
from mcp_server.pages import auth_page, payment_success_page, pricing_page
from mcp_server.schemas import (
    FreshnessResult,
    ParametersResult,
    ReadingsResult,
    SourcesResult,
)
from mcp_server.stripe_webhook import (
    create_checkout_endpoint,
    stripe_enabled,
    stripe_webhook_endpoint,
)
from mcp_server.supabase_client import SupabaseCircuitOpen, SupabaseReadClient

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

# Create the MCP server
mcp = MCPServer(
    "Geo-Insights Environmental Data",
    instructions=(
        "Dutch environmental data and climate adaptation tools. "
        "Sensor tools: real-time readings from 10 sources (KNMI, Luchtmeetnet, BRO, etc.) "
        "with 35 normalized parameters. "
        "Catalog tools: 44 BGI (Blue-Green Infrastructure) measures with performance data, "
        "costs, goal scores, and per-municipality policy requirements. "
        "Use search_bgi_measures to find measures, get_measure_detail for full specs, "
        "get_policy_requirements for local regulations, and rank_measures for recommendations. "
        "No authentication required."
    ),
    # MCP Apps (io.modelcontextprotocol/ui): interactive UI for supporting hosts.
    extensions=[apps],
    # Caching hints (SEP-2549, revision 2026-07-28). Only these six methods are
    # cacheable; tools/call is not, so live sensor readings are never cached.
    # All are "public": none of these results is user-specific. Premium gating
    # happens in tools/call, so no access decision rests on cacheScope.
    cache_hints={
        "server/discover": CacheHint(ttl_ms=86_400_000, scope="public"),  # 24h
        "tools/list": CacheHint(ttl_ms=86_400_000, scope="public"),  # 24h
        "resources/list": CacheHint(ttl_ms=86_400_000, scope="public"),  # 24h
        "resources/read": CacheHint(ttl_ms=3_600_000, scope="public"),  # 1h
    },
)

# Global FROST client (initialized on startup)
_frost_client: FrostReadClient | None = None


def _get_client() -> FrostReadClient:
    global _frost_client
    if _frost_client is None:
        _frost_client = FrostReadClient()
    return _frost_client


def _raise_frost_error(exc: Exception) -> NoReturn:
    """Convert FROST errors to ToolError (sets isError=true at protocol level)."""
    raise ToolError(json.dumps(classify_frost_error(exc)))


# Global Supabase client (initialized on startup)
_supabase_client: SupabaseReadClient | None = None


def _get_supabase() -> SupabaseReadClient:
    global _supabase_client
    if _supabase_client is None:
        _supabase_client = SupabaseReadClient()
    return _supabase_client


# Organization API keys -> premium (platform Epic 2 step 12, option B). One resolver per
# process, so its cache is shared by every request.
_key_resolver: ApiKeyResolver | None = None


def _get_key_resolver() -> ApiKeyResolver:
    global _key_resolver
    if _key_resolver is None:
        _key_resolver = ApiKeyResolver()
    return _key_resolver


def _raise_supabase_error(exc: Exception) -> NoReturn:
    """Convert Supabase errors to ToolError."""
    raise ToolError(json.dumps(classify_supabase_error(exc)))


# -- MCP Resources (static catalogs, no tool call needed) ------------------


@mcp.resource(
    "sensorthings://sources",
    name="sources",
    description=(
        "Catalog of all environmental data sources with station counts "
        "and geographic coverage. Returns a JSON array of sources."
    ),
    mime_type="application/json",
)
async def sources_resource() -> str:
    """Read handler for the sources resource."""
    result = await tool_impls.list_sources(_get_client())
    return json.dumps(result.model_dump())


@mcp.resource(
    "sensorthings://parameters",
    name="parameters",
    description=(
        "All 35 canonical environmental parameters with units, aliases, "
        "and CF Conventions definition URLs. In-memory lookup, no FROST query."
    ),
    mime_type="application/json",
)
async def parameters_resource() -> str:
    """Read handler for the parameters resource."""
    result = await tool_impls.get_parameters()
    return json.dumps(result.model_dump())


# -- MCP Tools -------------------------------------------------------------


@mcp.tool(
    title="List Environmental Data Sources",
    annotations=READ_ONLY_ANNOTATIONS,
)
async def list_sources() -> SourcesResult:
    """List all environmental data sources with station counts and geographic coverage.

    Call this first to discover which data sources are available and how many
    stations each one has. Returns sources with name, station_count,
    datastream_count, and source_attribution (CC-BY license info).

    Sources include KNMI (weather), Luchtmeetnet (air quality), BRO
    (groundwater), Samen Meten (citizen science), Sensor.Community, and more.

    Typical workflow: list_sources → get_parameters → get_latest_readings.

    On error, returns a structured error with cause (timeout, circuit_breaker_open,
    connection_failed) and retry_after_seconds.
    """
    start = time.monotonic()
    try:
        result = await tool_impls.list_sources(_get_client())
        request_logger.log("list_sources", int((time.monotonic() - start) * 1000), "", "", "ok")
        return result
    except (CircuitOpen, httpx.HTTPError, Exception) as exc:
        request_logger.log("list_sources", int((time.monotonic() - start) * 1000), "", "", "error")
        _raise_frost_error(exc)


@mcp.tool(
    title="List Environmental Parameters",
    annotations=READ_ONLY_ANNOTATIONS,
)
async def get_parameters() -> ParametersResult:
    """List all 35 available environmental parameters with units and aliases.

    Returns parameters with name, display_name, unit_display (human-readable),
    unit_ucum (formal UCUM code), definition_url (CF Conventions), and aliases.
    Use aliases in the 'parameter' argument of get_latest_readings or
    get_readings_history (e.g. "pm25", "temperature", "no2").

    No FROST query needed — this is an instant in-memory lookup. Call it to
    discover valid parameter names before querying readings.
    """
    start = time.monotonic()
    result = await tool_impls.get_parameters()
    request_logger.log("get_parameters", int((time.monotonic() - start) * 1000), "", "", "ok")
    return result


@mcp.tool(
    title="Get Latest Environmental Readings",
    annotations=READ_ONLY_ANNOTATIONS,
)
async def get_latest_readings(
    lat: float,
    lon: float,
    radius_km: float = 10.0,
    parameter: str | None = None,
    limit: int = 100,
) -> ReadingsResult:
    """Get the most recent environmental readings near a location.

    Args:
        lat: Latitude in WGS84 (e.g. 51.92 for Rotterdam)
        lon: Longitude in WGS84 (e.g. 4.47 for Rotterdam)
        radius_km: Search radius in kilometers (greater than 0, at most 50; default 10)
        parameter: Optional filter by parameter name or alias (e.g. "pm2_5",
                   "temperature", "pm25", "no2"). Use get_parameters() to see
                   all valid names and aliases.
        limit: Maximum number of readings to return (at least 1; default 100,
               values above 500 are capped at 500)

    Returns the single most recent reading per datastream within the radius,
    nearest first. Each reading includes parameter, value, unit, timestamp,
    station_name, lat, lon, distance_km, source, and source_attribution.
    truncated=true means more datastreams lie in the radius than one query can
    scan: narrow the radius or add a parameter.

    For time-range queries, use get_readings_history instead.

    Invalid coordinates, radius or limit return an error with the valid ranges.
    An unrecognized parameter returns an error with the full list of valid names.
    Errors carry "retryable": if true (timeout, circuit_breaker_open) wait
    retry_after_seconds; if false (query_rejected) retrying will not help.
    """
    start = time.monotonic()
    try:
        result = await tool_impls.get_latest_readings(
            _get_client(), lat, lon, radius_km, parameter, limit
        )
        request_logger.log("get_latest_readings", int((time.monotonic() - start) * 1000), "", "", "ok")
        return result
    except ToolError:
        request_logger.log("get_latest_readings", int((time.monotonic() - start) * 1000), "", "", "validation_error")
        raise
    except (CircuitOpen, httpx.HTTPError, Exception) as exc:
        request_logger.log("get_latest_readings", int((time.monotonic() - start) * 1000), "", "", "error")
        _raise_frost_error(exc)


@mcp.tool(
    title="Check Data Freshness",
    annotations=READ_ONLY_ANNOTATIONS,
)
async def get_data_freshness() -> FreshnessResult:
    """Check how fresh the data is for each of the 10 sources.

    Returns sources with latest_observation timestamp, age_seconds, and a
    status classification: "fresh" (<1h), "stale" (<24h), "offline" (>24h),
    or "unreachable" (query failed for that source).

    Use this to verify data availability before querying readings, or to
    monitor source health. Individual source failures are reported per-source
    (status: "unreachable") rather than failing the entire call.

    This is also the server's health check — if this tool works, the server
    is operational.
    """
    start = time.monotonic()
    try:
        result = await tool_impls.get_data_freshness(_get_client())
        request_logger.log("get_data_freshness", int((time.monotonic() - start) * 1000), "", "", "ok")
        return result
    except (CircuitOpen, httpx.HTTPError, Exception) as exc:
        request_logger.log("get_data_freshness", int((time.monotonic() - start) * 1000), "", "", "error")
        _raise_frost_error(exc)


# -- BGI Catalog Tools (Supabase-backed) ------------------------------------


@mcp.tool(
    title="Search BGI Measures",
    annotations=READ_ONLY_ANNOTATIONS,
)
async def search_bgi_measures(
    goal: str | None = None,
    category: str | None = None,
    keyword: str | None = None,
    limit: int = 20,
) -> SearchMeasuresResult:
    """Search the Blue-Green Infrastructure measure catalog (44 measures).

    All parameters are optional — call with no args to list all measures.

    Args:
        goal: Order by the score for one goal, best first: flood, heat, drought,
              biodiversity, social, economic. Any other value is an error.
        category: Filter by category: water_retention, heat_mitigation,
                  surface_water, biodiversity
        keyword: Search in name, Dutch name, and description (e.g. "dak", "roof");
                 at most 100 characters, matched literally
        limit: Max results (at least 1; default 20, max 50)

    Returns measures with goal scores, category, scale, and maintenance level.
    Use get_measure_detail for full specs on a specific measure.
    """
    start = time.monotonic()
    try:
        result = await catalog_tools.search_bgi_measures(
            _get_supabase(), goal, category, keyword, limit
        )
        request_logger.log("search_bgi_measures", int((time.monotonic() - start) * 1000), "", "", "ok")
        return result
    except ToolError:
        raise
    except (SupabaseCircuitOpen, httpx.HTTPError, Exception) as exc:
        request_logger.log("search_bgi_measures", int((time.monotonic() - start) * 1000), "", "", "error")
        _raise_supabase_error(exc)


@mcp.tool(
    title="Get BGI Measure Detail",
    annotations=READ_ONLY_ANNOTATIONS,
)
async def get_measure_detail(measure_id_or_slug: str) -> str:
    """Get full detail for one BGI measure: performance, costs, scores, constraints.

    Args:
        measure_id_or_slug: UUID or slug (e.g. "extensive-green-roof",
                           "bioswale-street", "permeable-pavement"). Use
                           search_bgi_measures to find valid slugs; a few
                           measures have no slug and are reached by UUID.

    Returns complete measure spec: description, all goal scores with confidence,
    performance parameters (retention, cooling, infiltration, etc.) with ranges
    and units, CAPEX/OPEX costs, site requirements, co-benefits, constraint
    compatibility, and evidence count.
    """
    start = time.monotonic()
    try:
        result = await catalog_tools.get_measure_detail(_get_supabase(), measure_id_or_slug)
        request_logger.log("get_measure_detail", int((time.monotonic() - start) * 1000), "", "", "ok")
        return json.dumps(result.model_dump())
    except ToolError:
        request_logger.log("get_measure_detail", int((time.monotonic() - start) * 1000), "", "", "validation_error")
        raise
    except (SupabaseCircuitOpen, httpx.HTTPError, Exception) as exc:
        request_logger.log("get_measure_detail", int((time.monotonic() - start) * 1000), "", "", "error")
        _raise_supabase_error(exc)


@mcp.tool(
    title="Get Municipality Policy Requirements",
    annotations=READ_ONLY_ANNOTATIONS,
)
async def get_policy_requirements(
    gemeente_code_or_name: str,
    measure_slug: str | None = None,
) -> PolicyResult:
    """Get BGI policy requirements for a Dutch municipality.

    Extracted from Officiele Bekendmakingen (official government publications).
    Shows what's required, recommended, or subsidized per gemeente.

    Args:
        gemeente_code_or_name: CBS code (e.g. "GM0599") or municipality name
                              (e.g. "Rotterdam"). A name is matched against the
                              municipalities that have requirements on record.
        measure_slug: Optional — filter to one measure's requirements

    Returns requirements grouped by type (subsidy, regulation, obligation)
    with document titles, dates, amounts, and source URLs.
    """
    start = time.monotonic()
    try:
        result = await catalog_tools.get_policy_requirements(
            _get_supabase(), gemeente_code_or_name, measure_slug
        )
        request_logger.log("get_policy_requirements", int((time.monotonic() - start) * 1000), "", "", "ok")
        return result
    except ToolError:
        request_logger.log("get_policy_requirements", int((time.monotonic() - start) * 1000), "", "", "validation_error")
        raise
    except (SupabaseCircuitOpen, httpx.HTTPError, Exception) as exc:
        request_logger.log("get_policy_requirements", int((time.monotonic() - start) * 1000), "", "", "error")
        _raise_supabase_error(exc)


@mcp.tool(
    title="Lookup Municipality",
    annotations=READ_ONLY_ANNOTATIONS,
)
async def lookup_municipality(
    name: str | None = None,
    province: str | None = None,
) -> MunicipalityResult:
    """Find Dutch municipalities by name or province.

    Returns CBS codes needed for other tools (get_policy_requirements,
    rank_measures). All 342 Dutch municipalities are searchable.

    Args:
        name: Partial name match (e.g. "Rotter" finds Rotterdam)
        province: Filter by province name (e.g. "Zuid-Holland")
    """
    start = time.monotonic()
    try:
        result = await catalog_tools.lookup_municipality(_get_supabase(), name, province)
        request_logger.log("lookup_municipality", int((time.monotonic() - start) * 1000), "", "", "ok")
        return result
    except (SupabaseCircuitOpen, httpx.HTTPError, Exception) as exc:
        request_logger.log("lookup_municipality", int((time.monotonic() - start) * 1000), "", "", "error")
        _raise_supabase_error(exc)


@mcp.tool(
    title="Rank BGI Measures for Municipality",
    annotations=READ_ONLY_ANNOTATIONS,
)
async def rank_measures(
    gemeente_code: str,
    goal: str | None = None,
    policy_profile: str = "Balanced",
    limit: int = 10,
    ctx: Context | None = None,
) -> RankResult:
    """Rank BGI measures for a municipality using policy-weighted scoring.

    Combines goal alignment, cost-effectiveness, and maintenance into a
    single ranked list. Use different policy profiles to see how priorities
    change the ranking.

    Args:
        gemeente_code: CBS municipality code (e.g. "GM0599" for Rotterdam).
                      Use lookup_municipality to find codes.
        goal: Optional boost for a specific goal (flood, heat, drought,
              biodiversity, social, economic)
        policy_profile: Scoring profile — one of: Balanced, Flood-focused,
                       Heat-focused, Drought-focused, Biodiversity-first,
                       Cost-efficient (default: Balanced)
        limit: Max results (default 10, max 50)

    Premium tool — requires mcp:tools:premium scope when premium gating is
    enabled (MCP_PREMIUM_GATING=true).
    """
    start = time.monotonic()
    if settings.premium_gating_enabled and ctx is not None:
        auth = await auth_from_request(ctx.headers, _get_key_resolver())
        require_scope(auth, SCOPE_PREMIUM)
    try:
        result = await catalog_tools.rank_measures(
            _get_supabase(), gemeente_code, goal, policy_profile, limit
        )
        request_logger.log("rank_measures", int((time.monotonic() - start) * 1000), "", "", "ok")
        return result
    except ToolError:
        request_logger.log("rank_measures", int((time.monotonic() - start) * 1000), "", "", "validation_error")
        raise
    except (SupabaseCircuitOpen, httpx.HTTPError, Exception) as exc:
        request_logger.log("rank_measures", int((time.monotonic() - start) * 1000), "", "", "error")
        _raise_supabase_error(exc)


@mcp.tool(
    title="Get Environmental Context for Location",
    annotations=READ_ONLY_ANNOTATIONS,
)
async def get_context_summary(lat: float, lon: float) -> ContextSummary:
    """Get environmental and socioeconomic context for a location in the Netherlands.

    Returns the neighborhood (buurt), municipality, population density,
    green space accessibility, health indicators, and livability scores.

    Args:
        lat: Latitude in WGS84 (e.g. 51.92 for Rotterdam)
        lon: Longitude in WGS84 (e.g. 4.47 for Rotterdam)

    Useful for understanding the local context before recommending BGI measures.
    """
    start = time.monotonic()
    try:
        result = await catalog_tools.get_context_summary(_get_supabase(), lat, lon)
        request_logger.log("get_context_summary", int((time.monotonic() - start) * 1000), "", "", "ok")
        return result
    except ToolError:
        request_logger.log("get_context_summary", int((time.monotonic() - start) * 1000), "", "", "validation_error")
        raise
    except (SupabaseCircuitOpen, httpx.HTTPError, Exception) as exc:
        request_logger.log("get_context_summary", int((time.monotonic() - start) * 1000), "", "", "error")
        _raise_supabase_error(exc)


@mcp.tool(
    title="Compare BGI Measures",
    annotations=READ_ONLY_ANNOTATIONS,
)
async def compare_measures(measure_slugs: list[str]) -> CompareResult:
    """Side-by-side comparison of 2-5 BGI measures.

    Args:
        measure_slugs: List of 2-5 different measure slugs (e.g.
                      ["extensive-green-roof", "bioswale-street"]). Use
                      search_bgi_measures to find valid slugs. Slugs that match
                      no measure are listed in not_found.

    Returns aligned comparison with goal scores, key performance parameters
    (retention, cooling, infiltration), costs, maintenance level, and scale.
    """
    start = time.monotonic()
    try:
        result = await catalog_tools.compare_measures(_get_supabase(), measure_slugs)
        request_logger.log("compare_measures", int((time.monotonic() - start) * 1000), "", "", "ok")
        return result
    except ToolError:
        request_logger.log("compare_measures", int((time.monotonic() - start) * 1000), "", "", "validation_error")
        raise
    except (SupabaseCircuitOpen, httpx.HTTPError, Exception) as exc:
        request_logger.log("compare_measures", int((time.monotonic() - start) * 1000), "", "", "error")
        _raise_supabase_error(exc)


# -- HTTP app ----------------------------------------------------------------


async def health_endpoint(request: Request) -> JSONResponse:
    """Liveness for the container healthcheck (GET /health in the FROST host's compose file).

    Answers without calling FROST or Supabase: Caddy waits for this container to be healthy,
    so a slow upstream must not mark it unhealthy. Upstream state is what /freshness reports."""
    return JSONResponse({"status": "ok"})


# Glama connector ownership verification
# https://glama.ai/mcp/connectors — must be served at /.well-known/glama.json
_GLAMA_CLAIM = {
    "$schema": "https://glama.ai/mcp/schemas/connector.json",
    "claim": "glama_claim_m6KSXae8bIt80Mim9KtadQUJo0DMEEzM",
}


async def _glama_claim_endpoint(request: Request) -> JSONResponse:
    return JSONResponse(_GLAMA_CLAIM)


ALLOWED_HOSTS = [
    "mcp.geo-insights.nl",
    "mcp-staging.geo-insights.nl",
    # Local runs, the MCP Inspector and the in-process contract tests (any port).
    "localhost:*",
    "127.0.0.1:*",
    "localhost",
]

# Browser clients send an Origin; anything not listed gets 403 "Invalid Origin header".
# claude.ai connectors call server-side (no Origin), but its browser features and the MCP
# Inspector (localhost) do send one.
ALLOWED_ORIGINS = [
    "https://claude.ai",
    "https://claude.com",
    "http://localhost:*",
    "http://127.0.0.1:*",
]


def build_app() -> Starlette:
    """The ASGI app: the MCP transport at /mcp plus the plain HTTP routes.

    A function so tests can build a fresh app: each app owns a session manager, and a
    session manager can be started only once.
    """
    starlette_app = mcp.streamable_http_app(
        host="0.0.0.0",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=ALLOWED_HOSTS,
            allowed_origins=ALLOWED_ORIGINS,
        ),
    )
    routes = [
        Route("/freshness", freshness_endpoint),
        Route("/health", health_endpoint),
        # Auth + Pricing HTML pages
        Route("/auth", auth_page),
        Route("/pricing", pricing_page),
        Route("/payment/success", payment_success_page),
        # Consent page of Supabase's OAuth 2.1 server (#50): Supabase sends users to
        # Site URL + "/oauth/consent", so the Site URL must be https://mcp.geo-insights.nl.
        Route("/oauth/consent", consent_page),
        Route("/.well-known/glama.json", _glama_claim_endpoint),
    ]
    # Stripe payment endpoints (only when STRIPE_SECRET_KEY is configured)
    if stripe_enabled():
        routes += [
            Route("/webhook/stripe", stripe_webhook_endpoint, methods=["POST"]),
            Route("/checkout", create_checkout_endpoint, methods=["POST"]),
        ]
    # In front of /mcp, so these paths never reach the MCP transport.
    for route in reversed(routes):
        starlette_app.routes.insert(0, route)
    return starlette_app


# No /.well-known/oauth-protected-resource: there is no OAuth authorization server
# behind this resource yet (Supabase's OAuth server is off), and advertising one
# makes strict clients try a login flow that cannot work. Anonymous calls get the
# free tier; premium comes from X-API-Key or a Supabase JWT. Real OAuth: see the
# GitHub issue "MCP server: OAuth login for claude.ai custom connectors".
app = build_app()
