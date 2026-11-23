"""Behaviour every RateLimiter must have. Run by unit (memory) and integration (Redis) tests."""

from collections.abc import Awaitable, Callable

import pytest

from agent_doorway.reliability.ratelimit import RateLimiter

# 3 requests per 0.6 s: one token comes back every 0.2 s. Short, so Redis can use real time.
CAPACITY, PER_SECONDS = 3, 0.6
Make = Callable[[], RateLimiter]
Advance = Callable[[float], Awaitable[None]]


async def admits_capacity_then_refuses(make: Make, advance: Advance) -> None:
    limiter = make()
    results = [(await limiter.hit("b", CAPACITY, PER_SECONDS)).allowed for _ in range(4)]
    assert results == [True, True, True, False]


async def refills_over_time(make: Make, advance: Advance) -> None:
    limiter = make()
    for _ in range(CAPACITY):
        await limiter.hit("b", CAPACITY, PER_SECONDS)
    await advance(0.25)  # a bit more than one token's worth
    assert (await limiter.hit("b", CAPACITY, PER_SECONDS)).allowed
    assert not (await limiter.hit("b", CAPACITY, PER_SECONDS)).allowed


async def retry_after_is_time_to_next_token(make: Make, advance: Advance) -> None:
    limiter = make()
    for _ in range(CAPACITY):
        await limiter.hit("b", CAPACITY, PER_SECONDS)
    decision = await limiter.hit("b", CAPACITY, PER_SECONDS)
    assert not decision.allowed
    assert decision.retry_after_seconds == pytest.approx(0.2, abs=0.05)


async def allowed_has_no_retry_after(make: Make, advance: Advance) -> None:
    decision = await make().hit("b", CAPACITY, PER_SECONDS)
    assert decision.allowed
    assert decision.retry_after_seconds == 0


async def buckets_are_independent(make: Make, advance: Advance) -> None:
    limiter = make()
    for _ in range(CAPACITY):
        await limiter.hit("key:a", CAPACITY, PER_SECONDS)
    assert not (await limiter.hit("key:a", CAPACITY, PER_SECONDS)).allowed
    assert (await limiter.hit("key:b", CAPACITY, PER_SECONDS)).allowed


ALL = [
    admits_capacity_then_refuses,
    refills_over_time,
    retry_after_is_time_to_next_token,
    allowed_has_no_retry_after,
    buckets_are_independent,
]
