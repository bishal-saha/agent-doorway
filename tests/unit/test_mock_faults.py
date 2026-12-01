"""Deterministic fault injection: the mock fails on purpose when its model name says so."""

import time

import pytest

from agent_doorway.providers.base import ChatRequest, Message, ProviderError, StreamStart, TextDelta
from agent_doorway.providers.mock import MockProvider

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def request(model: str) -> ChatRequest:
    return ChatRequest(model=model, messages=(Message("user", "where is my order"),), max_tokens=50)


@pytest.mark.parametrize("status", [500, 503, 429, 400])
async def test_error_mode_raises_status(status: int) -> None:
    provider = MockProvider()
    with pytest.raises(ProviderError) as info:
        await provider.complete(request(f"mock-error-{status}"))
    assert info.value.status == status
    with pytest.raises(ProviderError):
        _ = [event async for event in provider.stream(request(f"mock-error-{status}"))]


@pytest.mark.parametrize(("status", "retryable"), [(503, True), (429, True), (400, False)])
async def test_error_mode_retryable_flag(status: int, retryable: bool) -> None:
    with pytest.raises(ProviderError) as info:
        await MockProvider().complete(request(f"mock-error-{status}"))
    assert info.value.retryable is retryable


async def test_slow_mode_sleeps() -> None:
    started = time.monotonic()
    response = await MockProvider().complete(request("mock-slow-50"))
    assert time.monotonic() - started >= 0.05
    assert response.text == "Mock reply to: where is my order"


async def test_cut_mode_fails_mid_stream() -> None:
    events = []
    with pytest.raises(ProviderError) as info:
        async for event in MockProvider().stream(request("mock-cut")):
            events.append(event)
    assert events == [StreamStart(4), TextDelta("Mock")]  # the input count comes first
    assert info.value.retryable


async def test_plain_mock_unchanged() -> None:
    response = await MockProvider().complete(request("mock-anything-else"))
    assert response.text == "Mock reply to: where is my order"


async def test_calls_counted() -> None:
    provider = MockProvider()
    await provider.complete(request("mock"))
    with pytest.raises(ProviderError):
        await provider.complete(request("mock-error-503"))
    _ = [event async for event in provider.stream(request("mock"))]
    assert provider.calls == 3
