"""GET /freshness HTTP endpoint for operational monitoring.

Separate from the MCP get_data_freshness tool — this is a plain JSON HTTP
endpoint for health dashboards and monitoring, not for AI agents.
"""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse

from mcp_server.frost_client import CircuitOpen


async def freshness_endpoint(request: Request) -> JSONResponse:
    """Return per-source data freshness as plain JSON."""
    from mcp_server.server import cached_freshness

    try:
        data = await cached_freshness()
        return JSONResponse({"sources": data.model_dump()["sources"], "status": "ok"})
    except CircuitOpen:
        return JSONResponse(
            {"status": "error", "message": "FROST circuit breaker is open"},
            status_code=503,
        )
    except Exception:
        return JSONResponse(
            {"status": "error", "message": "Failed to query data freshness"},
            status_code=502,
        )
