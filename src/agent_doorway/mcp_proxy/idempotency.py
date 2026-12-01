"""Idempotency keys for write tools: a retried write runs once.

A client that retries a call after a timeout can't know whether the first attempt ran. If it sends
``_meta["idempotency-key"]``, the gateway remembers that key per tenant, server and tool:

- first call: ``begin`` returns "new" and marks the key pending; the result is stored on success;
- a repeat after success: ``begin`` returns the stored result, and the upstream is not called;
- a repeat while the first is still running: "pending", answered with a tool error;
- the tool answered with an error, or the call never left the gateway (egress refusal): the key
  is forgotten, so a retry really runs;
- the call timed out or failed after it was sent: the write may have happened, so the key is
  marked "unknown" for the full 24 hours and a retry is refused with an explanation, never run
  a second time.

Keys are only taken from the client: guessing them from arguments would merge two genuine,
identical refunds into one. Stored results live 24 hours; a pending marker expires after two
minutes, so a gateway that dies mid-call can't block the key for ever. If the store is down the
call runs anyway (fail open, as for rate limits in ADR 0004) and a warning is logged.
"""

import logging
import time
from collections.abc import Callable
from typing import Literal, Protocol

from mcp_types import CallToolResult
from redis.asyncio import Redis
from redis.exceptions import RedisError

log = logging.getLogger(__name__)

Begin = Literal["new", "pending", "unknown"] | CallToolResult
PENDING = "pending"
UNKNOWN = "unknown"


class IdempotencyStore(Protocol):
    async def begin(self, key: str) -> Begin: ...

    async def finish(self, key: str, result: CallToolResult) -> None: ...

    async def mark_unknown(self, key: str) -> None: ...

    async def abandon(self, key: str) -> None: ...


class MemoryStore:
    """For a single process and for tests."""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        ttl_seconds: float = 86_400,
        pending_seconds: float = 120,
    ) -> None:
        self._clock = clock
        self._ttl = ttl_seconds
        self._pending = pending_seconds
        # key -> (a stored result, or "pending" / "unknown", expiry)
        self._entries: dict[str, tuple[CallToolResult | str, float]] = {}

    async def begin(self, key: str) -> Begin:
        now = self._clock()
        entry = self._entries.get(key)
        if entry is not None and entry[1] > now:
            state = entry[0]
            if isinstance(state, CallToolResult):
                return state
            return "unknown" if state == UNKNOWN else "pending"
        self._entries[key] = (PENDING, now + self._pending)
        return "new"

    async def finish(self, key: str, result: CallToolResult) -> None:
        self._entries[key] = (result, self._clock() + self._ttl)

    async def mark_unknown(self, key: str) -> None:
        self._entries[key] = (UNKNOWN, self._clock() + self._ttl)

    async def abandon(self, key: str) -> None:
        self._entries.pop(key, None)


class RedisStore:
    """Shared by every replica: SET NX makes "who runs it" one atomic decision."""

    def __init__(
        self,
        redis: Redis,
        prefix: str = "doorway:idem",
        ttl_seconds: int = 86_400,
        pending_seconds: int = 120,
    ) -> None:
        self._redis = redis
        self._prefix = prefix
        self._ttl = ttl_seconds
        self._pending = pending_seconds

    def _key(self, key: str) -> str:
        return f"{self._prefix}:{key}"

    async def begin(self, key: str) -> Begin:
        name = self._key(key)
        if await self._redis.set(name, PENDING, nx=True, ex=self._pending):
            return "new"
        value = await self._redis.get(name)
        if value is None:  # expired between the two calls: try once more
            return (
                "new"
                if await self._redis.set(name, PENDING, nx=True, ex=self._pending)
                else "pending"
            )
        text = value.decode() if isinstance(value, bytes) else str(value)
        if text == PENDING:
            return "pending"
        if text == UNKNOWN:
            return "unknown"
        return CallToolResult.model_validate_json(text)

    async def finish(self, key: str, result: CallToolResult) -> None:
        await self._redis.set(self._key(key), result.model_dump_json(), ex=self._ttl)

    async def mark_unknown(self, key: str) -> None:
        await self._redis.set(self._key(key), UNKNOWN, ex=self._ttl)

    async def abandon(self, key: str) -> None:
        await self._redis.delete(self._key(key))


class FailOpenStore:
    """Wraps a store so that its outage never stops a call: without it, calls simply aren't
    deduplicated. One warning per minute at most."""

    def __init__(
        self, inner: IdempotencyStore, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._inner = inner
        self._clock = clock
        self._warned_at = float("-inf")

    def _warn(self, error: Exception) -> None:
        now = self._clock()
        if now - self._warned_at >= 60:
            self._warned_at = now
            log.warning(
                "idempotency store unavailable (%s); calls run without deduplication",
                type(error).__name__,
            )

    async def begin(self, key: str) -> Begin:
        try:
            return await self._inner.begin(key)
        except (RedisError, OSError) as error:
            self._warn(error)
            return "new"

    async def finish(self, key: str, result: CallToolResult) -> None:
        try:
            await self._inner.finish(key, result)
        except (RedisError, OSError) as error:
            self._warn(error)

    async def mark_unknown(self, key: str) -> None:
        try:
            await self._inner.mark_unknown(key)
        except (RedisError, OSError) as error:
            self._warn(error)

    async def abandon(self, key: str) -> None:
        try:
            await self._inner.abandon(key)
        except (RedisError, OSError) as error:
            self._warn(error)
