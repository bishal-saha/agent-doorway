"""How much a team has spent this month: a fast Redis counter, with Postgres as the truth.

The counter is only an index of ``usage_records``. When it is missing it is seeded from the
Postgres sum, never started from zero, which would let a team spend its budget twice. ``add`` only
increments an existing counter: if there is none, the next ``spent`` seeds it from Postgres, which
already includes the new record.

The counter can still drift from Postgres: an ``add`` lost to a Redis error or a cancelled request,
or a seed racing a concurrent ``add`` (the add lands before the seed and is lost, or after a seed
that already counted it and is counted twice). So the counter lives only ``COUNTER_TTL`` seconds and
is then re-seeded: any drift lasts a minute, not the rest of the month. A failed ``add`` also drops
the counter at once. When Redis fails, ``FallbackSpendTracker`` answers from Postgres.
"""

import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Protocol

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent_doorway.db.models import UsageRecord

SqlSpent = Callable[[uuid.UUID, str], Awaitable[int]]
COUNTER_TTL = 60  # seconds; bounds how long any drift from Postgres can last (one SUM a minute)

# Increment only if the counter exists; otherwise leave it to be seeded from Postgres.
ADD_IF_EXISTS = """
if redis.call('EXISTS', KEYS[1]) == 1 then
  return redis.call('INCRBY', KEYS[1], ARGV[1])
end
return nil
"""


def month_key(now: datetime) -> str:
    """The calendar month in UTC, e.g. "2026-12"."""
    return now.astimezone(UTC).strftime("%Y-%m")


def month_range(month: str) -> tuple[datetime, datetime]:
    year, number = (int(part) for part in month.split("-"))
    start = datetime(year, number, 1, tzinfo=UTC)
    end = datetime(year + number // 12, number % 12 + 1, 1, tzinfo=UTC)
    return start, end


class SpendTracker(Protocol):
    async def spent(self, team_id: uuid.UUID, month: str) -> int: ...

    async def add(self, team_id: uuid.UUID, month: str, micros: int) -> None: ...


class MemorySpendTracker:
    """For a single process and for tests."""

    def __init__(self) -> None:
        self._totals: dict[tuple[uuid.UUID, str], int] = defaultdict(int)

    async def spent(self, team_id: uuid.UUID, month: str) -> int:
        return self._totals[(team_id, month)]

    async def add(self, team_id: uuid.UUID, month: str, micros: int) -> None:
        self._totals[(team_id, month)] += micros


def sql_spent(sessions: async_sessionmaker[AsyncSession]) -> SqlSpent:
    """The source of truth: the sum of the team's recorded costs in that month."""

    async def spent(team_id: uuid.UUID, month: str) -> int:
        start, end = month_range(month)
        query = select(func.coalesce(func.sum(UsageRecord.cost_micros), 0)).where(
            UsageRecord.team_id == team_id,
            UsageRecord.created_at >= start,
            UsageRecord.created_at < end,
        )
        async with sessions() as session:
            return int((await session.execute(query)).scalar_one() or 0)

    return spent


class RedisSpendTracker:
    def __init__(self, redis: Redis, seed: SqlSpent, prefix: str = "doorway:spend") -> None:
        self._redis = redis
        self._seed = seed
        self._prefix = prefix
        self._add = redis.register_script(ADD_IF_EXISTS)

    def _key(self, team_id: uuid.UUID, month: str) -> str:
        return f"{self._prefix}:{team_id}:{month}"

    async def spent(self, team_id: uuid.UUID, month: str) -> int:
        key = self._key(team_id, month)
        value = await self._redis.get(key)
        if value is None:
            seeded = await self._seed(team_id, month)
            await self._redis.set(key, seeded, nx=True, ex=COUNTER_TTL)
            value = await self._redis.get(key)
        return int(value) if value is not None else 0

    async def add(self, team_id: uuid.UUID, month: str, micros: int) -> None:
        await self._add(keys=[self._key(team_id, month)], args=[micros])

    async def forget(self, team_id: uuid.UUID, month: str) -> None:
        """Drop the counter, so the next read re-seeds it from Postgres."""
        await self._redis.delete(self._key(team_id, month))


class FallbackSpendTracker:
    def __init__(self, primary: RedisSpendTracker, sql: SqlSpent) -> None:
        self._primary = primary
        self._sql = sql

    async def spent(self, team_id: uuid.UUID, month: str) -> int:
        try:
            return await self._primary.spent(team_id, month)
        except (RedisError, OSError):
            return await self._sql(team_id, month)

    async def add(self, team_id: uuid.UUID, month: str, micros: int) -> None:
        try:
            await self._primary.add(team_id, month, micros)
        except (RedisError, OSError):
            # Postgres has the record but the counter doesn't: drop it so the next read re-seeds.
            # If Redis is still failing, the counter expires within COUNTER_TTL anyway.
            try:
                await self._primary.forget(team_id, month)
            except (RedisError, OSError):
                pass
