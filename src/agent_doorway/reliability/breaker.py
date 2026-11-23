"""Circuit breakers: stop calling a provider that keeps failing, and test it again later.

closed ──(threshold failures within window)──► open ──(cooldown passes)──► half-open
  ▲                                              ▲                            │
  └──────────────(trial succeeds)────────────────┼──────(trial fails)─────────┘

While open, calls skip the provider at once (no waiting for a timeout). In half-open, exactly one
caller is let through as a trial; the rest keep skipping until the trial reports back.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol

from redis.asyncio import Redis

BreakerState = Literal["closed", "open", "half_open"]


@dataclass(frozen=True)
class BreakerConfig:
    failure_threshold: int = 5
    window_seconds: float = 60.0
    cooldown_seconds: float = 30.0
    trial_timeout_seconds: float = 10.0  # a trial that never reports back frees the slot after this


class Breaker(Protocol):
    async def allow(self, provider: str) -> bool: ...
    async def record_success(self, provider: str) -> None: ...
    async def record_failure(self, provider: str) -> None: ...
    async def state(self, provider: str) -> BreakerState: ...


@dataclass
class _Circuit:
    failures: int = 0
    window_ends: float = 0.0
    open_until: float = 0.0
    half_open: bool = False
    trial_until: float = 0.0


class MemoryBreaker:
    """Breaker state in this process only: for a single replica, and for unit tests."""

    def __init__(self, config: BreakerConfig, clock: Callable[[], float] = time.monotonic) -> None:
        self._config = config
        self._clock = clock
        self._circuits: dict[str, _Circuit] = {}

    def _circuit(self, provider: str) -> _Circuit:
        return self._circuits.setdefault(provider, _Circuit())

    async def allow(self, provider: str) -> bool:
        c, now = self._circuit(provider), self._clock()
        if now < c.open_until:
            return False
        if c.half_open:
            if now < c.trial_until:
                return False  # a trial is already running
            c.trial_until = now + self._config.trial_timeout_seconds
        return True

    async def record_success(self, provider: str) -> None:
        self._circuits[provider] = _Circuit()

    async def record_failure(self, provider: str) -> None:
        c, now, cfg = self._circuit(provider), self._clock(), self._config
        if c.half_open:
            c.open_until, c.trial_until = now + cfg.cooldown_seconds, 0.0
            return
        if now >= c.window_ends:
            c.failures, c.window_ends = 0, now + cfg.window_seconds
        c.failures += 1
        if c.failures >= cfg.failure_threshold:
            c.open_until, c.half_open, c.failures = now + cfg.cooldown_seconds, True, 0

    async def state(self, provider: str) -> BreakerState:
        c = self._circuit(provider)
        if self._clock() < c.open_until:
            return "open"
        return "half_open" if c.half_open else "closed"


# Each script runs atomically inside Redis, so replicas can't interleave half-way through.
# Expiry (PX) does the timing on the Redis server, so app servers' clocks never matter.
ALLOW = """
if redis.call('EXISTS', KEYS[1]) == 1 then return 0 end
if redis.call('EXISTS', KEYS[2]) == 1 then
  if redis.call('SET', KEYS[3], '1', 'NX', 'PX', ARGV[1]) then return 1 end
  return 0
end
return 1
"""

RECORD_FAILURE = """
if redis.call('EXISTS', KEYS[3]) == 1 then
  redis.call('SET', KEYS[2], '1', 'PX', ARGV[3])
  redis.call('DEL', KEYS[4])
  return 1
end
local failures = redis.call('INCR', KEYS[1])
if failures == 1 then redis.call('PEXPIRE', KEYS[1], ARGV[2]) end
if failures >= tonumber(ARGV[1]) then
  redis.call('SET', KEYS[2], '1', 'PX', ARGV[3])
  redis.call('SET', KEYS[3], '1')
  redis.call('DEL', KEYS[1])
  return 1
end
return 0
"""


def _ms(seconds: float) -> int:
    return max(1, int(seconds * 1000))


class RedisBreaker:
    """Breaker state in Redis, shared by every gateway replica.

    Keys per provider: ``failures`` (counter, expires with the window), ``open`` (exists while
    open, expires after the cooldown), ``half`` (set when the circuit opens, cleared on success)
    and ``trial`` (the half-open trial lock).
    """

    def __init__(
        self, redis: Redis, config: BreakerConfig, prefix: str = "doorway:breaker"
    ) -> None:
        self._redis = redis
        self._config = config
        self._prefix = prefix
        self._allow = redis.register_script(ALLOW)
        self._record_failure = redis.register_script(RECORD_FAILURE)

    def _keys(self, provider: str) -> dict[str, str]:
        base = f"{self._prefix}:{provider}"
        return {name: f"{base}:{name}" for name in ("failures", "open", "half", "trial")}

    async def allow(self, provider: str) -> bool:
        k = self._keys(provider)
        keys = [k["open"], k["half"], k["trial"]]
        return bool(await self._allow(keys=keys, args=[_ms(self._config.trial_timeout_seconds)]))

    async def record_success(self, provider: str) -> None:
        k = self._keys(provider)
        await self._redis.delete(k["failures"], k["half"], k["trial"])

    async def record_failure(self, provider: str) -> None:
        k, cfg = self._keys(provider), self._config
        await self._record_failure(
            keys=[k["failures"], k["open"], k["half"], k["trial"]],
            args=[cfg.failure_threshold, _ms(cfg.window_seconds), _ms(cfg.cooldown_seconds)],
        )

    async def state(self, provider: str) -> BreakerState:
        k = self._keys(provider)
        if await self._redis.exists(k["open"]):
            return "open"
        return "half_open" if await self._redis.exists(k["half"]) else "closed"
