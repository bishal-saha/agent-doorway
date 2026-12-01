"""The Redis idempotency store against a real Redis."""

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable

import pytest
from redis.asyncio import Redis
from testcontainers.community.redis import RedisContainer

from agent_doorway.mcp_proxy.idempotency import IdempotencyStore, RedisStore
from shared_idempotency import ALL

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


@pytest.fixture
async def client(redis: RedisContainer) -> AsyncIterator[Redis]:
    host, port = redis.get_container_host_ip(), redis.get_exposed_port(6379)
    connection = Redis.from_url(f"redis://{host}:{port}/0")
    yield connection
    await connection.aclose()


@pytest.mark.parametrize("behaviour", ALL, ids=lambda f: f.__name__)
async def test_redis_store(client: Redis, behaviour: Callable[..., Awaitable[None]]) -> None:
    prefix = f"test:{uuid.uuid4().hex}"

    async def make() -> IdempotencyStore:
        return RedisStore(client, prefix=prefix, ttl_seconds=60, pending_seconds=30)

    await behaviour(make)


async def test_pending_marker_expires(client: Redis) -> None:
    # A gateway that dies mid-call must not block the key forever.
    store = RedisStore(client, prefix=f"test:{uuid.uuid4().hex}", ttl_seconds=60, pending_seconds=1)
    assert await store.begin("k") == "new"
    import anyio

    await anyio.sleep(1.2)
    assert await store.begin("k") == "new"


async def test_counter_seeded_from_sql_when_missing(client: Redis) -> None:
    from agent_doorway.metering.spend import RedisSpendTracker

    team = uuid.uuid4()
    calls: list[str] = []

    async def sql_spent(team_id: uuid.UUID, month: str) -> int:
        calls.append(month)
        return 70_000  # what Postgres says was already spent

    tracker = RedisSpendTracker(client, sql_spent, prefix=f"test:{uuid.uuid4().hex}")
    await tracker.add(team, "2026-12", 5_000)  # no counter yet: not created from zero
    assert await tracker.spent(team, "2026-12") == 70_000  # seeded from Postgres
    await tracker.add(team, "2026-12", 5_000)
    assert await tracker.spent(team, "2026-12") == 75_000
    assert calls == ["2026-12"]  # seeded once
