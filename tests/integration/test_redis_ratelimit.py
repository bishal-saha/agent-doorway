"""The shared rate-limit behaviour on Redis, plus concurrency (needs Docker)."""

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable

import pytest
from redis.asyncio import Redis
from testcontainers.community.redis import RedisContainer

from agent_doorway.reliability.ratelimit import RateLimiter, RedisLimiter
from shared_ratelimit import ALL

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


@pytest.fixture
async def client(redis: RedisContainer) -> AsyncIterator[Redis]:
    host, port = redis.get_container_host_ip(), redis.get_exposed_port(6379)
    connection = Redis.from_url(f"redis://{host}:{port}/0")
    yield connection
    await connection.aclose()


@pytest.mark.parametrize("check", ALL, ids=lambda check: check.__name__)
async def test_redis_limiter(client: Redis, check: Callable[..., Awaitable[None]]) -> None:
    prefix = f"test:{uuid.uuid4().hex}"

    def make() -> RateLimiter:
        return RedisLimiter(client, prefix=prefix)

    await check(make, asyncio.sleep)


async def test_concurrent_requests_admit_exactly_capacity(client: Redis) -> None:
    # The Lua script is atomic, so 50 simultaneous hits can't over-admit.
    limiter = RedisLimiter(client, prefix=f"test:{uuid.uuid4().hex}")
    decisions = await asyncio.gather(*(limiter.hit("b", 10, 60) for _ in range(50)))
    assert sum(d.allowed for d in decisions) == 10


async def test_bucket_key_expires(client: Redis) -> None:
    prefix = f"test:{uuid.uuid4().hex}"
    await RedisLimiter(client, prefix=prefix).hit("b", 3, 0.6)
    ttl = await client.pttl(f"{prefix}:b")
    assert 0 < ttl <= 600  # idle buckets don't pile up in Redis
