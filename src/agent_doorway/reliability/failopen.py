"""Fail open: if Redis is unreachable, let requests through rather than refuse them.

Rate limits and circuit breakers protect the gateway and its upstreams; they are not worth an
outage of their own. When Redis errors, the wrapped limiter allows the request and the wrapped
breaker treats every target as healthy.

After an error, Redis is skipped for ``SKIP_SECONDS``: a Redis that times out costs a second per
call, and a request makes several calls, so retrying it every time would make "open" very slow.
A warning is logged at most once a minute, so an outage doesn't flood the logs.
"""

import logging
import time
from collections.abc import Callable

from redis.exceptions import RedisError

from agent_doorway.reliability.breaker import Breaker, BreakerState
from agent_doorway.reliability.ratelimit import Decision, RateLimiter

log = logging.getLogger(__name__)
SKIP_SECONDS = 5.0
WARN_EVERY_SECONDS = 60.0
REDIS_ERRORS = (RedisError, OSError)


class _Guard:
    """Remembers that Redis just failed, so callers can skip it for a while."""

    def __init__(self, what: str, clock: Callable[[], float]) -> None:
        self._what = what
        self._clock = clock
        self._skip_until = 0.0
        self._last_warning = -WARN_EVERY_SECONDS

    def skipping(self) -> bool:
        return self._clock() < self._skip_until

    def failed(self, exc: Exception) -> None:
        now = self._clock()
        self._skip_until = now + SKIP_SECONDS
        if now - self._last_warning >= WARN_EVERY_SECONDS:
            self._last_warning = now
            # The exception type only: Redis error text can include the connection URL.
            log.warning("%s unavailable (%s); allowing requests", self._what, type(exc).__name__)


class FailOpenLimiter:
    def __init__(self, inner: RateLimiter, clock: Callable[[], float] = time.monotonic) -> None:
        self._inner = inner
        self._guard = _Guard("rate limiter", clock)

    async def hit(self, bucket: str, capacity: int, per_seconds: float) -> Decision:
        if not self._guard.skipping():
            try:
                return await self._inner.hit(bucket, capacity, per_seconds)
            except REDIS_ERRORS as exc:
                self._guard.failed(exc)
        return Decision(allowed=True, retry_after_seconds=0)


class FailOpenBreaker:
    def __init__(self, inner: Breaker, clock: Callable[[], float] = time.monotonic) -> None:
        self._inner = inner
        self._guard = _Guard("circuit breaker", clock)

    async def allow(self, provider: str) -> bool:
        if not self._guard.skipping():
            try:
                return await self._inner.allow(provider)
            except REDIS_ERRORS as exc:
                self._guard.failed(exc)
        return True

    async def record_success(self, provider: str) -> None:
        if not self._guard.skipping():
            try:
                await self._inner.record_success(provider)
            except REDIS_ERRORS as exc:
                self._guard.failed(exc)

    async def record_failure(self, provider: str) -> None:
        if not self._guard.skipping():
            try:
                await self._inner.record_failure(provider)
            except REDIS_ERRORS as exc:
                self._guard.failed(exc)

    async def state(self, provider: str) -> BreakerState:
        if not self._guard.skipping():
            try:
                return await self._inner.state(provider)
            except REDIS_ERRORS as exc:
                self._guard.failed(exc)
        return "closed"
