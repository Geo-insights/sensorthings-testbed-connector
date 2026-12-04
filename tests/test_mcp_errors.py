"""Upstream errors: a refused query is a bug, not an outage.

Iust's test report (2026-12-04): every FROST 400 and Supabase 406 came back as
"temporarily unreachable, retry after 30 seconds", so an agent retries a server bug
forever. And each refused query counted towards the circuit breaker: five of them
closed the data source for five minutes for every caller.
"""

from __future__ import annotations

import httpx
import pytest

from mcp_server.errors import classify_frost_error, classify_supabase_error, is_rejected_request
from mcp_server.frost_client import CircuitOpen, FrostReadClient
from mcp_server.supabase_client import SupabaseCircuitOpen, SupabaseReadClient


def _status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://upstream.example/x")
    return httpx.HTTPStatusError("x", request=request, response=httpx.Response(status, request=request))


@pytest.mark.parametrize("status", [400, 404, 406])
def test_a_refused_query_is_not_retryable(status):
    for classify in (classify_frost_error, classify_supabase_error):
        shape = classify(_status_error(status))
        assert shape["error"] == "query_rejected"
        assert shape["retryable"] is False
        assert "retry_after_seconds" not in shape
        assert shape["cause"] == f"http_{status}"


@pytest.mark.parametrize("status", [408, 429, 500, 503])
def test_timeouts_rate_limits_and_server_errors_stay_retryable(status):
    assert classify_frost_error(_status_error(status))["retryable"] is True
    assert classify_supabase_error(_status_error(status))["retryable"] is True


def test_transport_errors_are_not_rejections():
    assert not is_rejected_request(httpx.ConnectError("down"))
    assert classify_frost_error(httpx.ReadTimeout("slow"))["retryable"] is True


def _transport(status: int) -> httpx.MockTransport:
    return httpx.MockTransport(lambda request: httpx.Response(status, json={"message": "nope"}))


@pytest.mark.asyncio
async def test_refused_frost_queries_do_not_open_the_circuit():
    client = FrostReadClient(base_url="https://frost.example/v1.1", username="", cb_threshold=3)
    client._client = httpx.AsyncClient(transport=_transport(400))
    for _ in range(5):
        with pytest.raises(httpx.HTTPStatusError):
            await client.get("Datastreams")
    assert client._cb_open_since is None
    client._client = httpx.AsyncClient(transport=_transport(503))
    for _ in range(3):
        with pytest.raises(httpx.HTTPStatusError):
            await client.get("Datastreams")
    with pytest.raises(CircuitOpen):
        await client.get("Datastreams")


@pytest.mark.asyncio
async def test_refused_supabase_queries_do_not_open_the_circuit():
    client = SupabaseReadClient(url="https://sb.example", anon_key="k", cb_threshold=3)
    client._client = httpx.AsyncClient(transport=_transport(406))
    for _ in range(5):
        with pytest.raises(httpx.HTTPStatusError):
            await client.get("municipalities", schema="geo_context")
    assert client._cb_open_since is None
    client._client = httpx.AsyncClient(transport=_transport(500))
    for _ in range(3):
        with pytest.raises(httpx.HTTPStatusError):
            await client.get("bgi_measures")
    with pytest.raises(SupabaseCircuitOpen):
        await client.get("bgi_measures")
