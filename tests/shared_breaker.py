"""Behaviour every Breaker implementation must have. Run by unit (memory) and integration (Redis).

Each check gets ``make`` (builds a breaker from a config) and ``advance`` (lets time pass: a fake
clock for the memory breaker, a real sleep for Redis, whose expiry runs on the server).
"""

from collections.abc import Awaitable, Callable

from agent_doorway.reliability.breaker import Breaker, BreakerConfig

# Short times so the Redis run can use real sleeps.
CONFIG = BreakerConfig(
    failure_threshold=3, window_seconds=0.6, cooldown_seconds=0.3, trial_timeout_seconds=0.5
)
Make = Callable[[BreakerConfig], Breaker]
Advance = Callable[[float], Awaitable[None]]


async def closed_until_threshold(make: Make, advance: Advance) -> None:
    breaker = make(CONFIG)
    for _ in range(CONFIG.failure_threshold - 1):
        await breaker.record_failure("p")
    assert await breaker.allow("p")
    assert await breaker.state("p") == "closed"


async def opens_after_threshold(make: Make, advance: Advance) -> None:
    breaker = make(CONFIG)
    for _ in range(CONFIG.failure_threshold):
        await breaker.record_failure("p")
    assert await breaker.state("p") == "open"
    assert not await breaker.allow("p")


async def half_open_allows_single_trial(make: Make, advance: Advance) -> None:
    breaker = make(CONFIG)
    for _ in range(CONFIG.failure_threshold):
        await breaker.record_failure("p")
    await advance(CONFIG.cooldown_seconds + 0.1)
    assert await breaker.state("p") == "half_open"
    # Only one caller gets to probe the provider; everyone else keeps skipping it.
    assert [await breaker.allow("p") for _ in range(5)] == [True, False, False, False, False]


async def trial_success_closes(make: Make, advance: Advance) -> None:
    breaker = make(CONFIG)
    for _ in range(CONFIG.failure_threshold):
        await breaker.record_failure("p")
    await advance(CONFIG.cooldown_seconds + 0.1)
    assert await breaker.allow("p")
    await breaker.record_success("p")
    assert await breaker.state("p") == "closed"
    assert await breaker.allow("p") and await breaker.allow("p")


async def trial_failure_reopens(make: Make, advance: Advance) -> None:
    breaker = make(CONFIG)
    for _ in range(CONFIG.failure_threshold):
        await breaker.record_failure("p")
    await advance(CONFIG.cooldown_seconds + 0.1)
    assert await breaker.allow("p")
    await breaker.record_failure("p")  # one failed trial is enough
    assert await breaker.state("p") == "open"
    assert not await breaker.allow("p")


async def stuck_trial_expires(make: Make, advance: Advance) -> None:
    breaker = make(CONFIG)
    for _ in range(CONFIG.failure_threshold):
        await breaker.record_failure("p")
    await advance(CONFIG.cooldown_seconds + 0.1)
    assert await breaker.allow("p")  # this trial never reports back
    await advance(CONFIG.trial_timeout_seconds + 0.1)
    assert await breaker.allow("p")  # so another caller may try


async def success_resets_count(make: Make, advance: Advance) -> None:
    breaker = make(CONFIG)
    for _ in range(CONFIG.failure_threshold - 1):
        await breaker.record_failure("p")
    await breaker.record_success("p")
    await breaker.record_failure("p")
    assert await breaker.state("p") == "closed"


async def failures_outside_window_dont_count(make: Make, advance: Advance) -> None:
    breaker = make(CONFIG)
    for _ in range(CONFIG.failure_threshold - 1):
        await breaker.record_failure("p")
    await advance(CONFIG.window_seconds + 0.1)
    await breaker.record_failure("p")
    assert await breaker.state("p") == "closed"


async def providers_are_independent(make: Make, advance: Advance) -> None:
    breaker = make(CONFIG)
    for _ in range(CONFIG.failure_threshold):
        await breaker.record_failure("anthropic")
    assert not await breaker.allow("anthropic")
    assert await breaker.allow("openai")


ALL = [
    closed_until_threshold,
    opens_after_threshold,
    half_open_allows_single_trial,
    trial_success_closes,
    trial_failure_reopens,
    stuck_trial_expires,
    success_resets_count,
    failures_outside_window_dont_count,
    providers_are_independent,
]
