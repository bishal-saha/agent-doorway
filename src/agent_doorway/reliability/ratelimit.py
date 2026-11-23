"""Token-bucket rate limits.

A bucket holds up to ``capacity`` tokens and refills continuously at ``capacity / per_seconds``
tokens a second. Each request takes one token; with none left it is refused, and the caller is
told how long until the next token. A full bucket allows a burst of ``capacity`` requests.
"""

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from redis.asyncio import Redis


@dataclass(frozen=True)
class Decision:
    allowed: bool
    retry_after_seconds: float  # 0 when allowed


class RateLimiter(Protocol):
    async def hit(self, bucket: str, capacity: int, per_seconds: float) -> Decision: ...


class MemoryLimiter:
    """Buckets in this process only: for a single replica, and for unit tests."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._buckets: dict[str, tuple[float, float]] = {}  # bucket -> (tokens, last refill)

    async def hit(self, bucket: str, capacity: int, per_seconds: float) -> Decision:
        now, rate = self._clock(), capacity / per_seconds
        tokens, last = self._buckets.get(bucket, (float(capacity), now))
        tokens = min(capacity, tokens + (now - last) * rate)
        if tokens >= 1:
            self._buckets[bucket] = (tokens - 1, now)
            return Decision(True, 0)
        self._buckets[bucket] = (tokens, now)
        return Decision(False, (1 - tokens) / rate)


# Atomic in Redis: read, refill, take and write happen as one step, so replicas and concurrent
# requests can never take the same token twice. Time comes from the Redis server's clock.
BUCKET_SCRIPT = """
local now_parts = redis.call('TIME')
local now = tonumber(now_parts[1]) * 1000 + math.floor(tonumber(now_parts[2]) / 1000)
local capacity = tonumber(ARGV[1])
local period = tonumber(ARGV[2])
local rate = capacity / period
local state = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(state[1]) or capacity
local ts = tonumber(state[2]) or now
tokens = math.min(capacity, tokens + math.max(0, now - ts) * rate)
local allowed, wait = 0, 0
if tokens >= 1 then
  tokens = tokens - 1
  allowed = 1
else
  wait = math.ceil((1 - tokens) / rate)
end
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'ts', now)
redis.call('PEXPIRE', KEYS[1], period)
return {allowed, wait}
"""


class RedisLimiter:
    """Buckets in Redis (one hash per bucket), shared by every gateway replica."""

    def __init__(self, redis: Redis, prefix: str = "doorway:rl") -> None:
        self._prefix = prefix
        self._script = redis.register_script(BUCKET_SCRIPT)

    async def hit(self, bucket: str, capacity: int, per_seconds: float) -> Decision:
        period_ms = max(1, math.ceil(per_seconds * 1000))
        allowed, wait_ms = await self._script(
            keys=[f"{self._prefix}:{bucket}"], args=[capacity, period_ms]
        )
        return Decision(bool(allowed), 0 if allowed else wait_ms / 1000)
