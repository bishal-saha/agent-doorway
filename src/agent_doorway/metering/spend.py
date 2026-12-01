"""How much a team has spent this month: a fast Redis counter, with Postgres as the truth.

The counter is only an index of ``usage_records``. When it is missing (first use this month, or
Redis was emptied) it is seeded once from the Postgres sum, never started from zero, which would
let a team spend its budget twice. ``add`` only increments an existing counter: if there is none,
the next ``spent`` seeds it from Postgres, which already includes the new record. When Redis fails,
``FallbackSpendTracker`` answers from Postgres, so an outage never lets a team overspend.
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
COUNTER_TTL = 40 * 24 * 3600  # a month and a bit: old months expire by themselves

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


class FallbackSpendTracker:
    def __init__(self, primary: SpendTracker, sql: SqlSpent) -> None:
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
            pass  # Postgres already has the record; the counter re-seeds from it
