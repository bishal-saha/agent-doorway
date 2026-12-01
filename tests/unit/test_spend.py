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

    async def forget(self, team_id: uuid.UUID, month: str) -> None:
        raise RedisConnectionError("redis is down")


async def test_redis_down_falls_back_to_sql_sum() -> None:
    async def sql_spent(team_id: uuid.UUID, month: str) -> int:
        return 123_456

    tracker = FallbackSpendTracker(DownTracker(), sql_spent)  # type: ignore[arg-type]
    await tracker.add(TEAM, "2026-12", 1)  # swallowed: Postgres already has the record
    assert await tracker.spent(TEAM, "2026-12") == 123_456


# ---- review fixes: the counter can't stay wrong for long --------------------------------------

from typing import Any  # noqa: E402

from agent_doorway.metering.spend import COUNTER_TTL, RedisSpendTracker  # noqa: E402


class FakeRedis:
    """Just enough Redis for RedisSpendTracker: get, set NX EX, delete, a script for add."""

    def __init__(self) -> None:
        self.values: dict[str, int] = {}
        self.expiry: dict[str, int] = {}
        self.fail_add = False

    async def get(self, key: str) -> int | None:
        return self.values.get(key)

    async def set(self, key: str, value: int, nx: bool = False, ex: int | None = None) -> None:
        if nx and key in self.values:
            return
        self.values[key] = value
        if ex is not None:
            self.expiry[key] = ex

    async def delete(self, key: str) -> None:
        self.values.pop(key, None)

    def register_script(self, script: str) -> Any:
        async def add(keys: list[str], args: list[int]) -> None:
            if self.fail_add:
                raise RedisConnectionError("blip")
            if keys[0] in self.values:
                self.values[keys[0]] += args[0]

        return add


def test_counter_expires_within_minutes() -> None:
    # Any drift between the counter and Postgres (a lost add, a seed racing an add) heals when
    # the counter expires and is re-seeded, so it must expire in minutes, not after the month.
    assert COUNTER_TTL <= 300


async def test_seeded_counter_gets_the_short_ttl() -> None:
    redis = FakeRedis()

    async def sql(team_id: uuid.UUID, month: str) -> int:
        return 10

    tracker = RedisSpendTracker(redis, sql)  # type: ignore[arg-type]
    assert await tracker.spent(TEAM, "2026-12") == 10
    assert list(redis.expiry.values()) == [COUNTER_TTL]


async def test_failed_add_drops_counter_so_next_read_reseeds() -> None:
    redis = FakeRedis()
    truth = {"spent": 0}

    async def sql(team_id: uuid.UUID, month: str) -> int:
        return truth["spent"]

    tracker = FallbackSpendTracker(RedisSpendTracker(redis, sql), sql)  # type: ignore[arg-type]
    assert await tracker.spent(TEAM, "2026-12") == 0  # seeded: 0
    truth["spent"] = 50_000  # the call's record is in Postgres...
    redis.fail_add = True
    await tracker.add(TEAM, "2026-12", 50_000)  # ...but the counter update fails
    redis.fail_add = False
    assert await tracker.spent(TEAM, "2026-12") == 50_000  # re-seeded, not stuck at 0
