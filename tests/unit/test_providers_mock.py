import pytest

from agent_doorway.providers.base import ChatRequest, Message, StreamEnd, TextDelta
from agent_doorway.providers.mock import MockProvider

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def request(*texts: str, max_tokens: int = 100, system: str | None = None) -> ChatRequest:
    # Alternate user / assistant turns, starting with the user.
    messages = tuple(
        Message(role="user" if i % 2 == 0 else "assistant", content=text)
        for i, text in enumerate(texts)
    )
    return ChatRequest(model="mock", messages=messages, max_tokens=max_tokens, system=system)


async def test_mock_complete_echoes_last_user_message() -> None:
    response = await MockProvider().complete(request("hello there", "hi", "where is my order"))
    assert response.text == "Mock reply to: where is my order"
    assert response.stop_reason == "end_turn"
    assert response.model == "mock"


async def test_mock_counts_tokens() -> None:
    # Input: system (2 words) + messages (2 + 1 words). Output: "Mock reply to: hello world".
    response = await MockProvider().complete(request("hello world", "ok", system="be kind"))
    assert response.usage.input_tokens == 5
    assert response.usage.output_tokens == 5


async def test_mock_truncates_at_max_tokens() -> None:
    response = await MockProvider().complete(request("one two three four", max_tokens=3))
    assert response.text == "Mock reply to:"
    assert response.stop_reason == "max_tokens"
    assert response.usage.output_tokens == 3


async def test_mock_stream_matches_complete() -> None:
    provider = MockProvider()
    req = request("where is my order")
    events = [event async for event in provider.stream(req)]
    deltas = [e for e in events if isinstance(e, TextDelta)]
    end = events[-1]
    assert isinstance(end, StreamEnd)
    assert len(deltas) == 7  # one per word
    complete = await provider.complete(req)
    assert "".join(d.text for d in deltas) == complete.text
    assert end.usage == complete.usage
    assert end.stop_reason == complete.stop_reason
