"""When Redis is down, rate limits and breakers step aside instead of failing requests."""

import logging
from collections.abc import Callable

import anyio
import pytest
from fastapi.testclient import TestClient
from redis.asyncio import Redis

from agent_doorway.reliability.breaker import BreakerConfig, RedisBreaker
from agent_doorway.reliability.failopen import SKIP_SECONDS, FailOpenBreaker, FailOpenLimiter
from agent_doorway.reliability.ratelimit import RedisLimiter

# Nothing listens on port 1, so every Redis call fails quickly with a connection error.
DEAD_REDIS = "redis://127.0.0.1:1/0"


def dead_redis() -> Redis:
    return Redis.from_url(DEAD_REDIS, socket_connect_timeout=0.5, socket_timeout=0.5)


def test_limiter_fails_open_on_redis_error(caplog: pytest.LogCaptureFixture) -> None:
    limiter = FailOpenLimiter(RedisLimiter(dead_redis()))
    with caplog.at_level(logging.WARNING):
        decision = anyio.run(limiter.hit, "b", 1, 60.0)
    assert decision.allowed
    assert "rate limiter unavailable" in caplog.text


def test_breaker_fails_open_on_redis_error(caplog: pytest.LogCaptureFixture) -> None:
    breaker = FailOpenBreaker(RedisBreaker(dead_redis(), BreakerConfig()))

    async def use() -> tuple[bool, str]:
        await breaker.record_failure("mock")
        await breaker.record_success("mock")
        return await breaker.allow("mock"), await breaker.state("mock")

    with caplog.at_level(logging.WARNING):
        assert anyio.run(use) == (True, "closed")
    assert "circuit breaker unavailable" in caplog.text


def test_warning_not_repeated_every_call(caplog: pytest.LogCaptureFixture) -> None:
    limiter = FailOpenLimiter(RedisLimiter(dead_redis()))

    async def many() -> None:
        for _ in range(5):
            await limiter.hit("b", 1, 60.0)

    with caplog.at_level(logging.WARNING):
        anyio.run(many)
    assert caplog.text.count("rate limiter unavailable") == 1


def test_request_succeeds_with_redis_down(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str]
) -> None:
    # The production defaults (Redis breaker + limiter), pointed at a Redis that isn't there.
    client = make_client(redis_reliability=True, redis_url=DEAD_REDIS)
    body = {"model": "mock", "messages": [{"role": "user", "content": "hi"}]}
    response = client.post("/v1/chat/completions", json=body, headers=auth_headers)
    assert response.status_code == 200


class Broken:
    """A limiter/breaker whose every call fails like an unreachable Redis, and counts calls."""

    def __init__(self) -> None:
        self.calls = 0

    async def _fail(self, *args: object) -> None:
        self.calls += 1
        raise ConnectionError("unreachable")

    hit = allow = record_success = record_failure = state = _fail


def test_after_an_error_redis_is_skipped_for_a_while() -> None:
    # A Redis that times out costs ~1 s per call; paying that on every call of every request
    # would make "fail open" painfully slow. After one error, skip Redis for a few seconds.
    now = [0.0]
    inner = Broken()
    limiter = FailOpenLimiter(inner, clock=lambda: now[0])  # type: ignore[arg-type]
    breaker = FailOpenBreaker(inner, clock=lambda: now[0])  # type: ignore[arg-type]

    async def round_of_calls() -> None:
        assert (await limiter.hit("b", 1, 60.0)).allowed
        assert await breaker.allow("mock/mock")
        await breaker.record_failure("mock/mock")

    anyio.run(round_of_calls)
    assert inner.calls == 2  # the limiter's and the breaker's first calls fail...
    anyio.run(round_of_calls)
    assert inner.calls == 2  # ...then both skip Redis without trying
    now[0] += SKIP_SECONDS + 0.1
    anyio.run(round_of_calls)
    assert inner.calls == 4  # and try again after the pause
