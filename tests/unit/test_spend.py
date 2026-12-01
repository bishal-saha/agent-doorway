"""Spend per team and month: a fast counter, Postgres as the source of truth."""

import uuid
from datetime import UTC, datetime

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from agent_doorway.metering.spend import FallbackSpendTracker, MemorySpendTracker, month_key

pytestmark = pytest.mark.anyio
TEAM = uuid.uuid4()


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def test_month_key_is_utc_calendar_month() -> None:
    assert month_key(datetime(2026, 11, 30, 23, 59, 59, tzinfo=UTC)) == "2026-11"
    assert month_key(datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)) == "2026-12"
    # 05:00 on 1 Dec in India is still 30 Nov in UTC.
    from datetime import timedelta, timezone

    ist = timezone(timedelta(hours=5, minutes=30))
    assert month_key(datetime(2026, 12, 1, 5, 0, tzinfo=ist)) == "2026-11"


async def test_memory_tracker_adds() -> None:
    tracker = MemorySpendTracker()
    await tracker.add(TEAM, "2026-12", 500)
    await tracker.add(TEAM, "2026-12", 250)
    assert await tracker.spent(TEAM, "2026-12") == 750
    assert await tracker.spent(TEAM, "2027-01") == 0


class DownTracker:
    async def spent(self, team_id: uuid.UUID, month: str) -> int:
        raise RedisConnectionError("redis is down")

    async def add(self, team_id: uuid.UUID, month: str, micros: int) -> None:
        raise RedisConnectionError("redis is down")


async def test_redis_down_falls_back_to_sql_sum() -> None:
    async def sql_spent(team_id: uuid.UUID, month: str) -> int:
        return 123_456

    tracker = FallbackSpendTracker(DownTracker(), sql_spent)
    await tracker.add(TEAM, "2026-12", 1)  # swallowed: Postgres already has the record
    assert await tracker.spent(TEAM, "2026-12") == 123_456
