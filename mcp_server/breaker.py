"""Circuit breaker for the upstreams (FROST, Supabase) and for each FROST source.

Closed: requests go through. ``threshold`` consecutive failures open it: for ``cooldown``
seconds every request fails at once with the breaker's exception, instead of each one
waiting for a timeout. After the cooldown it lets one request through (half-open): a
success closes it, a failure opens it for another cooldown.

Only failures that point at the upstream count: a refused query (HTTP 4xx) is our bug and
leaves the breaker alone. The callers decide that; this class only counts.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable

logger = logging.getLogger(__name__)


class CircuitBreaker:
    def __init__(
        self,
        name: str,
        *,
        threshold: int,
        cooldown: float,
        error: type[Exception],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.name = name
        self.threshold = threshold
        self.cooldown = cooldown
        self._error = error
        self._clock = clock
        self.failures = 0
        self._open_since: float | None = None

    @property
    def is_open(self) -> bool:
        return self._open_since is not None and self._clock() - self._open_since < self.cooldown

    @property
    def retry_after(self) -> int:
        """Seconds until the next probe is let through (0 when closed)."""
        if self._open_since is None:
            return 0
        return max(0, math.ceil(self.cooldown - (self._clock() - self._open_since)))

    def check(self) -> None:
        """Raise the breaker's error while it is open."""
        if self._open_since is None:
            return
        if self.is_open:
            raise self._error(
                f"{self.name} circuit open ({self.failures} failures, {self.retry_after}s until retry)"
            )
        logger.info("%s circuit half-open, letting a probe through", self.name)

    def record_success(self) -> None:
        if self.failures:
            logger.info("%s answered again, closing its circuit", self.name)
        self.failures = 0
        self._open_since = None

    def record_failure(self) -> None:
        self.failures += 1
        if self.failures >= self.threshold:
            if not self.is_open:
                logger.warning("%s circuit OPEN after %d consecutive failures", self.name, self.failures)
            self._open_since = self._clock()

    def reset(self) -> None:
        self.failures = 0
        self._open_since = None
