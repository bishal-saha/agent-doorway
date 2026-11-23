"""The shared breaker behaviour, on the Redis breaker with real time (needs Docker)."""

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable

import pytest
from redis.asyncio import Redis
from testcontainers.community.redis import RedisContainer

from agent_doorway.reliability.breaker import Breaker, BreakerConfig, RedisBreaker
from shared_breaker import ALL, CONFIG

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


@pytest.fixture
async def client(redis: RedisContainer) -> AsyncIterator[Redis]:
    host, port = redis.get_container_host_ip(), redis.get_exposed_port(6379)
    connection = Redis.from_url(f"redis://{host}:{port}/0")
    yield connection
    await connection.aclose()


@pytest.mark.parametrize("check", ALL, ids=lambda check: check.__name__)
async def test_redis_breaker(client: Redis, check: Callable[..., Awaitable[None]]) -> None:
    prefix = f"test:{uuid.uuid4().hex}"  # each test gets its own keys

    def make(config: BreakerConfig) -> Breaker:
        return RedisBreaker(client, config, prefix=prefix)

    await check(make, asyncio.sleep)


async def test_state_shared_between_instances(client: Redis) -> None:
    # Two gateway replicas = two breaker objects over the same Redis.
    prefix = f"test:{uuid.uuid4().hex}"
    one, two = (
        RedisBreaker(client, CONFIG, prefix=prefix),
        RedisBreaker(client, CONFIG, prefix=prefix),
    )
    for _ in range(CONFIG.failure_threshold):
        await one.record_failure("anthropic")
    assert not await two.allow("anthropic")
