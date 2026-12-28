"""Read-only async FROST OData client for the MCP server.

Queries Things, Datastreams, and Observations via the SensorThings v1.1 API.

Two levels of circuit breaker (``mcp_server.breaker``):

- one for FROST as a whole, opened by consecutive failures of ordinary queries, or of
  any query when FROST cannot be reached at all (connection refused, DNS);
- one per source, for the per-source queries of list_sources and get_data_freshness
  (``source=``). A query that is slow or fails for one source opens only that source's
  breaker: the source is reported unreachable at once, and the other sources and the
  other tools keep working. Before, five timeouts on one silent source opened the
  breaker for every FROST tool.
"""

from __future__ import annotations

import base64
import logging
from typing import Any

import httpx

from mcp_server.breaker import CircuitBreaker
from mcp_server.config import settings

logger = logging.getLogger(__name__)


class CircuitOpen(Exception):
    """Raised when the circuit breaker is open (FROST unreachable)."""


class FrostReadClient:
    """Async read-only client for FROST SensorThings OData API."""

    def __init__(
        self,
        base_url: str = settings.frost_base_url,
        username: str = settings.frost_auth_username,
        password: str = settings.frost_auth_password,
        timeout: float = settings.frost_timeout_seconds,
        cb_threshold: int = settings.circuit_breaker_threshold,
        cb_cooldown: float = settings.circuit_breaker_cooldown_seconds,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout

        headers: dict[str, str] = {"Accept": "application/json"}
        if username:
            cred = base64.b64encode(f"{username}:{password}".encode()).decode()
            headers["Authorization"] = f"Basic {cred}"

        self._client = httpx.AsyncClient(
            headers=headers,
            timeout=httpx.Timeout(timeout),
            transport=transport,
        )

        self.breaker = CircuitBreaker("FROST", threshold=cb_threshold, cooldown=cb_cooldown, error=CircuitOpen)
        self._source_breakers: dict[str, CircuitBreaker] = {}

    def source_breaker(self, source: str) -> CircuitBreaker:
        breaker = self._source_breakers.get(source)
        if breaker is None:
            breaker = CircuitBreaker(
                f"FROST source {source}",
                threshold=settings.source_breaker_threshold,
                cooldown=settings.source_breaker_cooldown_seconds,
                error=CircuitOpen,
            )
            self._source_breakers[source] = breaker
        return breaker

    def reset_breaker(self) -> None:
        """Close every breaker (tests; an operator could expose it later)."""
        self.breaker.reset()
        for breaker in self._source_breakers.values():
            breaker.reset()

    # -- OData queries -----------------------------------------------------

    async def get(
        self, path: str, params: dict[str, str] | None = None, *, source: str | None = None
    ) -> dict[str, Any]:
        """GET a FROST OData endpoint. Returns parsed JSON dict.

        ``source``: the query is about one source; its failures count against that
        source's breaker (see the module docstring). Raises CircuitOpen while a breaker
        that applies is open, or the httpx error.
        """
        self.breaker.check()
        own = self.source_breaker(source) if source else self.breaker
        own.check()
        url = f"{self._base_url}/{path.lstrip('/')}"
        try:
            resp = await self._client.get(url, params=params)
            resp.raise_for_status()
        except Exception as exc:
            from mcp_server.errors import is_rejected_request

            if is_rejected_request(exc):
                # FROST answered, it refused this query: our bug, not an outage.
                # Logged with FROST's message; never trips a breaker.
                assert isinstance(exc, httpx.HTTPStatusError)
                logger.error("FROST rejected %s (HTTP %d): %s", path,
                             exc.response.status_code, exc.response.text[:500])
            elif isinstance(exc, httpx.ConnectError):
                self.breaker.record_failure()  # FROST itself is unreachable
            else:
                own.record_failure()
            raise
        own.record_success()
        self.breaker.record_success()  # FROST answered
        return resp.json()  # type: ignore[no-any-return]

    async def get_things(
        self,
        top: int = 1000,
        skip: int = 0,
        expand: str | None = None,
        filter_: str | None = None,
        count: bool = False,
        source: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, str] = {"$top": str(top), "$skip": str(skip)}
        if expand:
            params["$expand"] = expand
        if filter_:
            params["$filter"] = filter_
        if count:
            params["$count"] = "true"
        return await self.get("Things", params, source=source)

    async def get_datastreams(
        self,
        top: int = 1000,
        skip: int = 0,
        expand: str | None = None,
        filter_: str | None = None,
        count: bool = False,
        source: str | None = None,
        select: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, str] = {"$top": str(top), "$skip": str(skip)}
        if select:
            params["$select"] = select
        if expand:
            params["$expand"] = expand
        if filter_:
            params["$filter"] = filter_
        if count:
            params["$count"] = "true"
        return await self.get("Datastreams", params, source=source)

    async def get_observations(
        self,
        top: int = 100,
        skip: int = 0,
        expand: str | None = None,
        filter_: str | None = None,
        orderby: str | None = None,
        count: bool = False,
        select: str | None = None,
        source: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, str] = {"$top": str(top), "$skip": str(skip)}
        if select:
            params["$select"] = select
        if expand:
            params["$expand"] = expand
        if filter_:
            params["$filter"] = filter_
        if orderby:
            params["$orderby"] = orderby
        if count:
            params["$count"] = "true"
        return await self.get("Observations", params, source=source)

    async def close(self) -> None:
        await self._client.aclose()
