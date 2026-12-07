"""Agent-ready error shapes for MCP tool responses.

Every error follows the contract: what, fix, recovery (retry timing + side effects),
code, and redaction (no internal URLs or credentials). Returned as MCP isError=true.
"""

from __future__ import annotations

from typing import Any


def rate_limit_error(limit: int, retry_after_seconds: int) -> dict[str, Any]:
    return {
        "error": "rate_limit_exceeded",
        "message": f"Rate limit of {limit} req/min exceeded",
        "fix": f"Wait {retry_after_seconds} seconds before retrying",
        "retry_after_seconds": retry_after_seconds,
        "side_effects": "none",
    }


def sensor_data_unavailable(
    retry_after_seconds: int = 60,
    cause: str = "unknown",
) -> dict[str, Any]:
    return {
        "error": "sensor_data_unavailable",
        "message": "Environmental sensor data source is temporarily unreachable",
        "cause": cause,
        "fix": f"Retry after {retry_after_seconds} seconds",
        "retry_after_seconds": retry_after_seconds,
        "retryable": True,
        "side_effects": "none",
    }


def is_rejected_request(exc: Exception) -> bool:
    """True for an upstream 4xx other than 408/429: the query itself was refused.

    Retrying the same request cannot help, so it must not be reported as an outage
    (an agent told "retry after 30 s" retries a server bug forever) and must not
    count towards a circuit breaker (a few bad queries would close the data source
    for every caller).
    """
    import httpx

    if not isinstance(exc, httpx.HTTPStatusError):
        return False
    status = exc.response.status_code
    return 400 <= status < 500 and status not in (408, 429)


def query_rejected(source: str, status: int) -> dict[str, Any]:
    """The upstream refused the query this server built: a server-side fault, not an outage."""
    return {
        "error": "query_rejected",
        "message": (
            f"The {source} rejected the query this server built for your request "
            f"(HTTP {status}). This is a server-side fault, not a temporary outage."
        ),
        "cause": f"http_{status}",
        "fix": "Do not retry the same request; it will fail the same way. Report it to the server operator.",
        "retryable": False,
        "side_effects": "none",
    }


def classify_frost_error(exc: Exception) -> dict[str, Any]:
    """Classify a FROST error into an agent-ready error shape with cause detail."""
    import httpx

    from mcp_server.frost_client import CircuitOpen

    if isinstance(exc, CircuitOpen):
        return sensor_data_unavailable(
            retry_after_seconds=60,
            cause="circuit_breaker_open (data source had repeated failures, backing off)",
        )
    if isinstance(exc, (httpx.ReadTimeout, TimeoutError)):
        # TimeoutError: the tool's own time budget ran out (MCP_TOOL_TIMEOUT_SECONDS).
        return sensor_data_unavailable(
            retry_after_seconds=30,
            cause="timeout (data source query took too long)",
        )
    if isinstance(exc, httpx.ConnectTimeout):
        return sensor_data_unavailable(
            retry_after_seconds=60,
            cause="connection_timeout (could not reach data source)",
        )
    if isinstance(exc, httpx.ConnectError):
        return sensor_data_unavailable(
            retry_after_seconds=60,
            cause="connection_failed (DNS or network error reaching data source)",
        )
    if is_rejected_request(exc):
        assert isinstance(exc, httpx.HTTPStatusError)
        return query_rejected("sensor data source", exc.response.status_code)
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return sensor_data_unavailable(
            retry_after_seconds=30,
            cause=f"http_{status} (data source returned error status {status})",
        )
    return sensor_data_unavailable(
        retry_after_seconds=60,
        cause=f"{type(exc).__name__}",
    )


def invalid_parameter(value: str, valid_values: list[str]) -> dict[str, Any]:
    return {
        "error": "invalid_parameter",
        "retryable": False,
        "message": f"Parameter '{value}' is not recognized",
        "fix": "Use one of the valid parameter names listed in valid_values",
        "valid_values": valid_values,
    }


def classify_supabase_error(exc: Exception) -> dict[str, Any]:
    """Classify a Supabase PostgREST error into an agent-ready error shape."""
    import httpx

    from mcp_server.supabase_client import SupabaseCircuitOpen

    if is_rejected_request(exc):
        assert isinstance(exc, httpx.HTTPStatusError)
        return query_rejected("BGI catalog data source", exc.response.status_code)
    base = {
        "error": "catalog_unavailable",
        "message": "BGI catalog data source is temporarily unreachable",
        "retryable": True,
        "side_effects": "none",
    }
    if isinstance(exc, SupabaseCircuitOpen):
        return {**base, "cause": "circuit_breaker_open", "fix": "Retry after 60 seconds", "retry_after_seconds": 60}
    if isinstance(exc, (httpx.ReadTimeout, TimeoutError)):
        return {**base, "cause": "timeout", "fix": "Retry after 30 seconds", "retry_after_seconds": 30}
    if isinstance(exc, httpx.ConnectTimeout):
        return {**base, "cause": "connection_timeout", "fix": "Retry after 60 seconds", "retry_after_seconds": 60}
    if isinstance(exc, httpx.ConnectError):
        return {**base, "cause": "connection_failed", "fix": "Retry after 60 seconds", "retry_after_seconds": 60}
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return {**base, "cause": f"http_{status}", "fix": "Retry after 30 seconds", "retry_after_seconds": 30}
    return {**base, "cause": type(exc).__name__, "fix": "Retry after 60 seconds", "retry_after_seconds": 60}


def invalid_coordinates(lat: float, lon: float) -> dict[str, Any]:
    return {
        "error": "invalid_coordinates",
        "retryable": False,
        "message": f"Coordinates lat={lat}, lon={lon} are outside valid range",
        "fix": "Latitude must be between -90 and 90, longitude between -180 and 180",
    }
