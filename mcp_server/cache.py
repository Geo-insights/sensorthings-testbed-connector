"""A small in-process TTL cache for upstream reads.

- Single flight: concurrent callers for the same key share one upstream request.
- A caller that gives up (its tool timed out) does not cancel the shared request: the
  result still lands in the cache for the next caller.
- Errors are never cached.
- Bounded: the least recently used entries go first past ``max_entries``.
- A TTL of 0 or less turns the cache off for that call.

Per process, so each replica has its own cache; that is fine for data that is the same
for every caller (catalog rows, source counts). Never cache anything that depends on who
asks: API-key resolution has its own client, outside this cache.
"""

from __future__ import annotations

import asyncio
import copy
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Hashable
from typing import Any


class TTLCache:
    def __init__(self, *, max_entries: int = 2048, clock: Callable[[], float] = time.monotonic) -> None:
        self._max = max_entries
        self._clock = clock
        self._entries: OrderedDict[Hashable, tuple[float, Any]] = OrderedDict()  # key -> (expires, value)
        self._loading: dict[Hashable, asyncio.Task[Any]] = {}
        self.hits = 0
        self.misses = 0

    def __len__(self) -> int:
        return len(self._entries)

    def clear(self) -> None:
        self._entries.clear()

    async def get_or_load(
        self,
        key: Hashable,
        ttl: float | Callable[[Any], float],
        load: Callable[[], Awaitable[Any]],
    ) -> Any:
        """The cached value for ``key``, or ``load()``'s result, kept for ``ttl`` seconds.

        ``ttl`` may be a function of the result, e.g. a shorter life for a partial result.
        The value is deep-copied on the way out, so a caller that changes it cannot change
        what the next caller gets.
        """
        now = self._clock()
        entry = self._entries.get(key)
        if entry is not None and entry[0] > now:
            self._entries.move_to_end(key)
            self.hits += 1
            return copy.deepcopy(entry[1])
        self.misses += 1

        task = self._loading.get(key)
        if task is None:
            task = asyncio.ensure_future(self._load(key, ttl, load))
            # Read the outcome even when every caller has given up, so a failure is
            # not reported as "exception was never retrieved".
            task.add_done_callback(lambda t: t.cancelled() or t.exception())
            self._loading[key] = task
        return copy.deepcopy(await asyncio.shield(task))

    async def _load(self, key: Hashable, ttl: float | Callable[[Any], float], load: Callable[[], Awaitable[Any]]) -> Any:
        try:
            value = await load()
        finally:
            self._loading.pop(key, None)
        seconds = ttl(value) if callable(ttl) else ttl
        if seconds > 0:
            self._entries[key] = (self._clock() + seconds, value)
            self._entries.move_to_end(key)
            while len(self._entries) > self._max:
                self._entries.popitem(last=False)
        return value
