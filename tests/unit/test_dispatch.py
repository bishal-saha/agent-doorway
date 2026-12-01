"""Dispatcher: retries, circuit breaker and fallback, with fake sleep and deterministic faults."""

from collections.abc import AsyncIterator

import pytest

from agent_doorway.providers.base import (
    ChatRequest,
    ChatResponse,
    Message,
    ProviderError,
    StreamEvent,
    StreamStart,
    TextDelta,
)
from agent_doorway.providers.http import RETRYABLE_STATUSES
from agent_doorway.providers.mock import MockProvider
from agent_doorway.providers.router import ProviderRouter
from agent_doorway.reliability.breaker import BreakerConfig, MemoryBreaker
from agent_doorway.reliability.dispatch import AllTargetsFailed, Dispatcher, Served
from agent_doorway.reliability.retry import RetryPolicy

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Flaky(MockProvider):
    """Fails the first `failures` calls with `status`, then behaves like the mock."""

    def __init__(self, name: str, failures: int, status: int = 503) -> None:
        self.name, self.failures, self.status = name, failures, status

    async def complete(self, request: ChatRequest) -> ChatResponse:
        self.calls += 1
        if self.calls <= self.failures:
            raise ProviderError(self.name, self.status, "flaky", self.status in RETRYABLE_STATUSES)
        return await MockProvider.complete(self, request)

    async def stream(self, request: ChatRequest) -> AsyncIterator[StreamEvent]:
        self.calls += 1
        if self.calls <= self.failures:
            raise ProviderError(self.name, self.status, "flaky", True)
        async for event in MockProvider().stream(request):
            yield event


def request(model: str) -> ChatRequest:
    return ChatRequest(model=model, messages=(Message("user", "hi"),), max_tokens=20)


class Setup:
    def __init__(
        self, providers: dict[str, MockProvider], routes: dict[str, list[str]], threshold: int = 5
    ) -> None:
        self.delays: list[float] = []
        self.breaker = MemoryBreaker(BreakerConfig(failure_threshold=threshold))

        async def sleep(seconds: float) -> None:
            self.delays.append(seconds)

        self.dispatcher = Dispatcher(
            ProviderRouter(providers, routes=routes),
            self.breaker,
            RetryPolicy(max_attempts=3, base_seconds=0.2, cap_seconds=2.0),
            sleep=sleep,
            rand=lambda: 1.0,
        )


async def test_success_first_try() -> None:
    s = Setup({"mock": MockProvider()}, {})
    response, served = await s.dispatcher.complete(request("mock"))
    assert response.text == "Mock reply to: hi"
    assert served == Served(provider="mock", model="mock", attempts=1)
    assert s.delays == []


async def test_retryable_retried_then_succeeds() -> None:
    flaky = Flaky("mock", failures=2)
    s = Setup({"mock": flaky}, {})
    _, served = await s.dispatcher.complete(request("mock"))
    assert served.attempts == 3
    assert s.delays == pytest.approx([0.2, 0.4])  # backoff between tries


async def test_non_retryable_not_retried() -> None:
    flaky = Flaky("mock", failures=5, status=401)  # e.g. our upstream key is wrong
    flaky_ok = MockProvider()
    flaky_ok.name = "openai"
    s = Setup({"mock": flaky, "openai": flaky_ok}, {"chain": ["mock", "gpt-x"]})
    _, served = await s.dispatcher.complete(request("chain"))
    assert flaky.calls == 1  # not retried...
    assert served.provider == "openai"  # ...but the next target is tried


async def test_request_error_raised_at_once() -> None:
    # A bad request would fail on every provider: no retry, no fallback, breaker untouched.
    s = Setup({"mock": MockProvider(), "openai": MockProvider()}, {"c": ["mock-error-400", "gpt"]})
    with pytest.raises(ProviderError) as info:
        await s.dispatcher.complete(request("c"))
    assert info.value.status == 400
    assert s.breaker._circuit("mock/mock-error-400").failures == 0


async def test_attempts_capped() -> None:
    mock = MockProvider()
    s = Setup({"mock": mock}, {})
    with pytest.raises(AllTargetsFailed) as info:
        await s.dispatcher.complete(request("mock-error-503"))
    assert mock.calls == 3
    assert info.value.attempts == 3
    assert info.value.last is not None and info.value.last.status == 503


async def test_falls_back_to_next_target() -> None:
    mock = MockProvider()
    s = Setup({"mock": mock}, {"smart": ["mock-error-503", "mock"]})
    response, served = await s.dispatcher.complete(request("smart"))
    assert served == Served(provider="mock", model="mock", attempts=4)
    assert response.text == "Mock reply to: hi"


async def test_open_breaker_skipped() -> None:
    primary, backup = MockProvider(), MockProvider()
    primary.name = "anthropic"
    s = Setup({"anthropic": primary, "mock": backup}, {"smart": ["claude-x", "mock"]})
    for _ in range(5):
        await s.breaker.record_failure("anthropic/claude-x")  # breakers are per target
    _, served = await s.dispatcher.complete(request("smart"))
    assert primary.calls == 0  # skipped at once, no timeout spent on it
    assert served.provider == "mock"


async def test_failures_open_breaker() -> None:
    s = Setup({"mock": MockProvider()}, {}, threshold=2)
    for _ in range(2):  # one failure per request (after its retries), threshold 2
        with pytest.raises(AllTargetsFailed):
            await s.dispatcher.complete(request("mock-error-503"))
    assert await s.breaker.state("mock/mock-error-503") == "open"


async def test_one_breaker_failure_per_request() -> None:
    # 3 attempts are one failed request, not 3 failures: a short blip mustn't open the circuit.
    s = Setup({"mock": MockProvider()}, {})
    with pytest.raises(AllTargetsFailed):
        await s.dispatcher.complete(request("mock-error-503"))
    assert s.breaker._circuit("mock/mock-error-503").failures == 1


async def test_client_404_does_not_trip_breaker() -> None:
    # A typo in a model name is the client's mistake: it must not take the provider down for
    # every other tenant.
    s = Setup({"mock": MockProvider()}, {}, threshold=1)
    for _ in range(3):
        with pytest.raises(AllTargetsFailed):
            await s.dispatcher.complete(request("mock-error-404"))
    assert await s.breaker.state("mock/mock-error-404") == "closed"
    _, served = await s.dispatcher.complete(request("mock"))
    assert served.attempts == 1


async def test_breaker_is_per_target() -> None:
    # Same provider, two models: the failing one opens, its sibling keeps answering.
    s = Setup({"mock": MockProvider()}, {"smart": ["mock-error-503", "mock"]}, threshold=2)
    for _ in range(2):
        _, served = await s.dispatcher.complete(request("smart"))
        assert served.attempts == 4
    _, served = await s.dispatcher.complete(request("smart"))
    assert served.attempts == 1  # the open target is skipped at once
    assert await s.breaker.state("mock/mock") == "closed"


async def test_all_breakers_open() -> None:
    s = Setup({"mock": MockProvider()}, {})
    for _ in range(5):
        await s.breaker.record_failure("mock/mock")
    with pytest.raises(AllTargetsFailed) as info:
        await s.dispatcher.complete(request("mock"))
    assert info.value.last is None  # nothing was even tried
    assert info.value.all_open


async def test_stream_retried_before_first_event() -> None:
    flaky = Flaky("mock", failures=1)
    s = Setup({"mock": flaky}, {})
    events, served = await s.dispatcher.stream(request("mock"))
    text = "".join([e.text async for e in events if isinstance(e, TextDelta)])
    assert text == "Mock reply to: hi"
    assert served.attempts == 2


async def test_stream_not_retried_after_first_event() -> None:
    mock = MockProvider()
    s = Setup({"mock": mock}, {})
    events, _ = await s.dispatcher.stream(request("mock-cut"))
    assert await anext(events) == StreamStart(1)  # sent together with the first content
    assert await anext(events) == TextDelta("Mock")
    with pytest.raises(ProviderError):
        await anext(events)
    assert mock.calls == 1  # the half-sent answer is not replayed
    assert s.breaker._circuit("mock/mock-cut").failures == 1  # but the failure is recorded


async def test_stream_close_closes_source() -> None:
    closed = []

    class Tracking(MockProvider):
        async def stream(self, request: ChatRequest) -> AsyncIterator[StreamEvent]:
            try:
                async for event in MockProvider().stream(request):
                    yield event
            finally:
                closed.append(True)

    s = Setup({"mock": Tracking()}, {})
    events, _ = await s.dispatcher.stream(request("mock"))
    await anext(events)
    await events.aclose()  # e.g. the client disconnected
    assert closed == [True]


async def test_empty_stream_is_provider_error() -> None:
    class Empty(MockProvider):
        async def stream(self, request: ChatRequest) -> AsyncIterator[StreamEvent]:
            return
            yield  # pragma: no cover

    s = Setup({"mock": Empty()}, {})
    with pytest.raises(AllTargetsFailed):
        await s.dispatcher.stream(request("mock"))
