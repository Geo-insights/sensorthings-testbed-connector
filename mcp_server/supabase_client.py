"""Read-only async PostgREST client for Supabase.

Queries the bgi_catalog schema (the only one PostgREST exposes) via the Supabase REST API
with the anon key. A circuit breaker (``mcp_server.breaker``) stops calls to an unreachable
Supabase; a TTL cache (``mcp_server.cache``) answers repeated catalog reads, when the
client is built with ``cache_ttl``.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx

from mcp_server.breaker import CircuitBreaker
from mcp_server.cache import TTLCache
from mcp_server.config import settings

logger = logging.getLogger(__name__)


class SupabaseCircuitOpen(Exception):
    """Raised when the Supabase circuit breaker is open."""


class SupabaseReadClient:
    """Async read-only PostgREST client for Supabase."""

    def __init__(
        self,
        url: str = settings.supabase_project_url,
        anon_key: str = settings.supabase_anon_key,
        timeout: float = settings.frost_timeout_seconds,
        cb_threshold: int = settings.circuit_breaker_threshold,
        cb_cooldown: float = settings.circuit_breaker_cooldown_seconds,
        transport: httpx.AsyncBaseTransport | None = None,
        cache_ttl: float = 0.0,
    ) -> None:
        self._base_url = url.rstrip("/")
        self._rest_url = f"{self._base_url}/rest/v1"
        self._timeout = timeout

        self._client = httpx.AsyncClient(
            headers={
                "apikey": anon_key,
                "Authorization": f"Bearer {anon_key}",
                "Accept": "application/json",
            },
            timeout=httpx.Timeout(timeout),
            transport=transport,
        )

        self.breaker = CircuitBreaker("Supabase", threshold=cb_threshold, cooldown=cb_cooldown,
                                      error=SupabaseCircuitOpen)
        # Catalog reads are the same for every caller and change rarely (a catalog
        # update, a new policy document): kept for cache_ttl seconds; 0 turns it off.
        self.cache_ttl = cache_ttl
        self.cache = TTLCache()

    def reset_breaker(self) -> None:
        """Close the breaker (tests; an operator could expose it later)."""
        self.breaker.reset()

    async def get(
        self,
        table: str,
        *,
        schema: str = "bgi_catalog",
        params: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """GET rows from a PostgREST table endpoint.

        Returns parsed JSON list. Raises on HTTP or circuit errors.
        """
        key = ("get", schema, table, tuple(sorted((params or {}).items())))
        return await self.cache.get_or_load(key, self.cache_ttl, lambda: self._get(table, schema, params))  # type: ignore[no-any-return]

    async def _get(self, table: str, schema: str, params: dict[str, str] | None) -> list[dict[str, Any]]:
        self.breaker.check()
        url = f"{self._rest_url}/{table}"
        headers = {"Accept-Profile": schema}
        try:
            resp = await self._client.get(
                url, params=params or {}, headers=headers,
            )
            resp.raise_for_status()
        except Exception as exc:
            self._on_error(f"{schema}.{table}", exc)
            raise
        self.breaker.record_success()
        data = resp.json()
        return data if isinstance(data, list) else [data]

    def _on_error(self, what: str, exc: Exception) -> None:
        """A refused query (4xx) is logged and leaves the breaker alone; anything else counts."""
        from mcp_server.errors import is_rejected_request

        if is_rejected_request(exc):
            assert isinstance(exc, httpx.HTTPStatusError)
            # PostgREST's error body (code, message, hint) names no keys or row data.
            logger.error("Supabase rejected %s (HTTP %d): %s", what,
                         exc.response.status_code, exc.response.text[:500])
        else:
            self.breaker.record_failure()

    async def rpc(
        self,
        function_name: str,
        *,
        schema: str = "bgi_catalog",
        params: dict[str, Any] | None = None,
    ) -> Any:
        """Call a Supabase RPC function via PostgREST (read-only functions only)."""
        key = ("rpc", schema, function_name, json.dumps(params or {}, sort_keys=True, default=str))
        return await self.cache.get_or_load(key, self.cache_ttl, lambda: self._rpc(function_name, schema, params))

    async def _rpc(self, function_name: str, schema: str, params: dict[str, Any] | None) -> Any:
        self.breaker.check()
        url = f"{self._rest_url}/rpc/{function_name}"
        headers = {"Content-Profile": schema}
        try:
            resp = await self._client.post(
                url, json=params or {}, headers=headers,
            )
            resp.raise_for_status()
        except Exception as exc:
            self._on_error(f"{schema}.rpc.{function_name}", exc)
            raise
        self.breaker.record_success()
        return resp.json()

    async def close(self) -> None:
        await self._client.aclose()
