"""Tests for the MCP server's circuit breaker and TTL cache.

protects: breaker opens at the threshold, fails fast while open, lets one probe through
          after the cooldown, closes on success; cache answers within the TTL, shares one
          upstream call between concurrent callers, never caches errors, survives a caller
          that gives up, stays bounded, hands out copies
fails_when: a breaker never opens or never closes; the cache calls upstream once per
            caller, keeps an error, or lets one caller change another's result
no_claim: wall-clock timing (both take an injected clock)
"""

from __future__ import annotations

import asyncio

import pytest

from mcp_server.breaker import CircuitBreaker
from mcp_server.cache import TTLCache


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Down(Exception):
    pass


def _breaker(clock: Clock) -> CircuitBreaker:
    return CircuitBreaker("test", threshold=3, cooldown=60, error=Down, clock=clock)


# -- CircuitBreaker ----------------------------------------------------------------


def test_breaker_opens_at_the_threshold_and_fails_fast() -> None:
    clock = Clock()
    breaker = _breaker(clock)
    breaker.record_failure()
    breaker.record_failure()
    breaker.check()  # two failures: still closed
    breaker.record_failure()
    assert breaker.is_open
    with pytest.raises(Down, match="60s until retry"):
        breaker.check()


def test_breaker_lets_a_probe_through_after_the_cooldown() -> None:
    clock = Clock()
    breaker = _breaker(clock)
    for _ in range(3):
        breaker.record_failure()
    clock.now += 30
    assert breaker.retry_after == 30
    with pytest.raises(Down):
        breaker.check()
    clock.now += 31
    breaker.check()  # half-open: no exception


def test_failed_probe_opens_it_for_another_cooldown() -> None:
    clock = Clock()
    breaker = _breaker(clock)
    for _ in range(3):
        breaker.record_failure()
    clock.now += 61
    breaker.check()
    breaker.record_failure()
    with pytest.raises(Down):
        breaker.check()
    clock.now += 59
    with pytest.raises(Down):
        breaker.check()


def test_success_closes_it() -> None:
    clock = Clock()
    breaker = _breaker(clock)
    for _ in range(3):
        breaker.record_failure()
    breaker.record_success()
    assert not breaker.is_open and breaker.failures == 0 and breaker.retry_after == 0
    breaker.check()


# -- TTLCache ------------------------------------------------------------------------


class Upstream:
    def __init__(self) -> None:
        self.calls = 0
        self.fail = False
        self.gate: asyncio.Event | None = None

    async def __call__(self) -> dict[str, list[int]]:
        self.calls += 1
        if self.gate is not None:
            await self.gate.wait()
        if self.fail:
            raise Down("upstream down")
        return {"rows": [self.calls]}


@pytest.mark.asyncio
async def test_cache_answers_within_the_ttl_and_reloads_after() -> None:
    clock, upstream = Clock(), Upstream()
    cache = TTLCache(clock=clock)
    assert await cache.get_or_load("k", 60, upstream) == {"rows": [1]}
    clock.now += 59
    assert await cache.get_or_load("k", 60, upstream) == {"rows": [1]}
    clock.now += 2
    assert await cache.get_or_load("k", 60, upstream) == {"rows": [2]}
    assert (cache.hits, cache.misses) == (1, 2)


@pytest.mark.asyncio
async def test_concurrent_callers_share_one_upstream_call() -> None:
    upstream = Upstream()
    upstream.gate = asyncio.Event()
    cache = TTLCache()
    callers = [asyncio.ensure_future(cache.get_or_load("k", 60, upstream)) for _ in range(20)]
    await asyncio.sleep(0)
    upstream.gate.set()
    assert {str(r) for r in await asyncio.gather(*callers)} == {"{'rows': [1]}"}
    assert upstream.calls == 1


@pytest.mark.asyncio
async def test_errors_are_not_cached() -> None:
    upstream = Upstream()
    upstream.fail = True
    cache = TTLCache()
    with pytest.raises(Down):
        await cache.get_or_load("k", 60, upstream)
    upstream.fail = False
    assert await cache.get_or_load("k", 60, upstream) == {"rows": [2]}


@pytest.mark.asyncio
async def test_a_caller_that_gives_up_does_not_cancel_the_load() -> None:
    upstream = Upstream()
    upstream.gate = asyncio.Event()
    cache = TTLCache()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(cache.get_or_load("k", 60, upstream), timeout=0.01)
    upstream.gate.set()
    await asyncio.sleep(0.01)
    assert await cache.get_or_load("k", 60, upstream) == {"rows": [1]}
    assert upstream.calls == 1


@pytest.mark.asyncio
async def test_ttl_can_depend_on_the_result() -> None:
    clock, upstream = Clock(), Upstream()
    cache = TTLCache(clock=clock)
    short_for_partial = lambda r: 5 if r["rows"][0] == 1 else 60  # noqa: E731
    await cache.get_or_load("k", short_for_partial, upstream)
    clock.now += 6
    assert await cache.get_or_load("k", short_for_partial, upstream) == {"rows": [2]}


@pytest.mark.asyncio
async def test_zero_ttl_turns_it_off() -> None:
    upstream = Upstream()
    cache = TTLCache()
    await cache.get_or_load("k", 0, upstream)
    await cache.get_or_load("k", 0, upstream)
    assert upstream.calls == 2 and len(cache) == 0


@pytest.mark.asyncio
async def test_cache_is_bounded() -> None:
    upstream = Upstream()
    cache = TTLCache(max_entries=10)
    for i in range(50):
        await cache.get_or_load(i, 60, upstream)
    assert len(cache) == 10


@pytest.mark.asyncio
async def test_callers_get_copies() -> None:
    upstream = Upstream()
    cache = TTLCache()
    first = await cache.get_or_load("k", 60, upstream)
    first["rows"].append(99)
    assert await cache.get_or_load("k", 60, upstream) == {"rows": [1]}
