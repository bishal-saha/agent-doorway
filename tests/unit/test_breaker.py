"""The shared breaker behaviour, on the in-memory breaker with a fake clock."""

from collections.abc import Awaitable, Callable

import pytest

from agent_doorway.reliability.breaker import Breaker, BreakerConfig, MemoryBreaker
from shared_breaker import ALL, Make

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.parametrize("check", ALL, ids=lambda check: check.__name__)
async def test_memory_breaker(check: Callable[..., Awaitable[None]]) -> None:
    now = [1000.0]

    def make(config: BreakerConfig) -> Breaker:
        return MemoryBreaker(config, clock=lambda: now[0])

    async def advance(seconds: float) -> None:
        now[0] += seconds

    maker: Make = make
    await check(maker, advance)
