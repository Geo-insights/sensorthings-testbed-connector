"""Contract-test harness: the official MCP Python client against a real HTTP server.

Two targets, chosen by environment:

- **In-process** (default, CI): a fresh ``mcp_server.server.build_app()`` served by uvicorn
  on 127.0.0.1 in a background thread, with fake FROST and Supabase upstreams
  (``mcp_fakes``) behind the real clients. Everything from the HTTP request to the
  upstream query runs for real; only the upstream network is fake.
- **Remote** (``MCP_CONTRACT_URL`` set, e.g. staging): the same tests against that URL,
  with ``MCP_CONTRACT_TOKEN`` (free account) and ``MCP_CONTRACT_PREMIUM_TOKEN`` (premium)
  as bearer tokens. Tests that depend on the fake data are marked ``inprocess_only`` and
  skipped there.
"""

from __future__ import annotations

import os
import socket
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx2
import mcp_fakes
import pytest
import uvicorn
from mcp.client.client import Client
from mcp.client.streamable_http import streamable_http_client

REMOTE_URL = os.environ.get("MCP_CONTRACT_URL", "").strip()


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if not REMOTE_URL:
        return
    skip = pytest.mark.skip(reason="needs the fake upstreams; MCP_CONTRACT_URL points at a real server")
    for item in items:
        if "inprocess_only" in item.keywords:
            item.add_marker(skip)


@dataclass
class Target:
    """Where the contract tests connect, and how to get in."""

    url: str
    headers: dict[str, str] = field(default_factory=dict)
    premium_headers: dict[str, str] = field(default_factory=dict)
    frost: mcp_fakes.FakeUpstream | None = None
    supabase: mcp_fakes.FakeUpstream | None = None
    remote: bool = False

    def client(self, headers: dict[str, str] | None = None, **kwargs: Any) -> Client:
        """An MCP client for this target. ``headers`` replaces the default free-account login."""
        http = httpx2.AsyncClient(
            headers=self.headers if headers is None else headers,
            timeout=httpx2.Timeout(30.0, read=60.0),
        )
        return Client(streamable_http_client(self.url, http_client=http), **kwargs)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def install_fakes() -> tuple[mcp_fakes.FakeUpstream, mcp_fakes.FakeUpstream]:
    """Point the server's upstream singletons at fresh fakes."""
    from mcp_server import server
    from mcp_server.auth import ApiKeyResolver, JwtVerifier
    from mcp_server.frost_client import FrostReadClient
    from mcp_server.oauth_server import GeoInsightsOAuthProvider, OAuthTokenVerifier, UserScopeLookup
    from mcp_server.oauth_store import OAuthStore
    from mcp_server.supabase_client import SupabaseReadClient

    frost, supabase = mcp_fakes.make_frost(), mcp_fakes.make_supabase()
    server._frost_client = FrostReadClient(base_url=mcp_fakes.FROST_BASE, transport=frost.transport())
    server._supabase_client = SupabaseReadClient(url=mcp_fakes.SUPABASE_URL, anon_key="anon",
                                                 cache_ttl=server.settings.cache_catalog_seconds,
                                                 transport=supabase.transport())
    server._jwt_verifier = JwtVerifier(issuer=mcp_fakes.ISSUER, jwks_url=mcp_fakes.JWKS_URL,
                                       audiences=["authenticated"], hs256_secret="",
                                       transport=supabase.transport())
    server._key_resolver = ApiKeyResolver(mcp_fakes.SUPABASE_URL, "service-role-test",
                                          transport=supabase.transport())
    server._oauth_provider = GeoInsightsOAuthProvider(
        OAuthStore(":memory:"), issuer=server.settings.oauth_issuer,
        resources={server.settings.premium_url, server.settings.resource_url})
    server._oauth_verifier = OAuthTokenVerifier(server._oauth_provider, UserScopeLookup(
        mcp_fakes.SUPABASE_URL, "service-role-test", transport=supabase.transport()))
    return frost, supabase


@pytest.fixture(scope="session")
def mcp_target() -> Iterator[Target]:
    if REMOTE_URL:
        token = os.environ.get("MCP_CONTRACT_TOKEN", "")
        premium = os.environ.get("MCP_CONTRACT_PREMIUM_TOKEN", "")
        yield Target(
            url=REMOTE_URL,
            headers={"Authorization": f"Bearer {token}"} if token else {},
            premium_headers={"Authorization": f"Bearer {premium}"} if premium else {},
            remote=True,
        )
        return

    from mcp_server import server

    frost, supabase = install_fakes()
    port = _free_port()
    config = uvicorn.Config(server.build_app(), host="127.0.0.1", port=port, log_level="warning")
    uv = uvicorn.Server(config)
    thread = threading.Thread(target=uv.run, name="mcp-contract-server", daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not uv.started:
        if time.monotonic() > deadline or not thread.is_alive():
            raise RuntimeError("in-process MCP server did not start")
        time.sleep(0.05)
    try:
        yield Target(
            url=f"http://127.0.0.1:{port}/mcp",
            headers={"Authorization": f"Bearer {mcp_fakes.oauth_token(mcp_fakes.FREE_USER)}"},
            premium_headers={"Authorization": f"Bearer {mcp_fakes.oauth_token(mcp_fakes.PREMIUM_USER)}"},
            frost=frost,
            supabase=supabase,
        )
    finally:
        uv.should_exit = True
        thread.join(timeout=10)


def reset_breakers() -> None:
    """Close the upstream circuit breakers (an outage test opens them for minutes)."""
    from mcp_server import server

    for client in (server._frost_client, server._supabase_client):
        if client is not None and hasattr(client, "reset_breaker"):
            client.reset_breaker()
    server.clear_caches()  # a cached result from one test must not answer the next


@pytest.fixture
def fakes(mcp_target: Target) -> Iterator[Target]:
    """The in-process target with healthy fakes and closed breakers, before and after."""
    mcp_fakes.clear(mcp_target.frost, mcp_target.supabase)
    reset_breakers()
    yield mcp_target
    mcp_fakes.clear(mcp_target.frost, mcp_target.supabase)
    reset_breakers()


def error_body(result: Any) -> dict[str, Any]:
    """The JSON error object of an isError tool result.

    The SDK prefixes the tool's message ("Error executing tool x: {...}"); the JSON after
    the prefix is what an agent reads.
    """
    import json

    assert result.is_error, result
    text = result.content[0].text
    return dict(json.loads(text[text.index("{"):]))
