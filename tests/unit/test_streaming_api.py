import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agent_doorway.api.streaming import prime, sse
from agent_doorway.providers.base import ChatRequest, ProviderError, StreamEvent, TextDelta
from agent_doorway.providers.mock import MockProvider
from agent_doorway.providers.router import ProviderRouter

OPENAI = "/v1/chat/completions"
ANTHROPIC = "/v1/messages"
MESSAGES = [{"role": "user", "content": "where is my order"}]


class FailAfter(MockProvider):
    """Streams `good` events from the mock, then fails like an upstream dropping mid-answer."""

    def __init__(self, good: int) -> None:
        self.good = good

    async def stream(self, request: ChatRequest) -> AsyncIterator[StreamEvent]:
        count = 0
        async for event in super().stream(request):
            if count == self.good:
                raise ProviderError("mock", 503, "connection reset", retryable=True)
            count += 1
            yield event


def records(text: str) -> list[tuple[str | None, str]]:
    """Split an SSE body into (event, data) pairs."""
    out = []
    for block in text.strip().split("\n\n"):
        event, data = None, ""
        for line in block.splitlines():
            if line.startswith("event: "):
                event = line.removeprefix("event: ")
            elif line.startswith("data: "):
                data = line.removeprefix("data: ")
        out.append((event, data))
    return out


def openai_stream(client: TestClient, headers: dict[str, str], **extra: Any) -> Any:
    body = {"model": "mock", "messages": MESSAGES, "stream": True, **extra}
    return client.post(OPENAI, json=body, headers=headers)


def anthropic_stream(client: TestClient, headers: dict[str, str]) -> Any:
    body = {"model": "mock", "max_tokens": 100, "messages": MESSAGES, "stream": True}
    return client.post(ANTHROPIC, json=body, headers=headers)


def test_sse_format() -> None:
    assert sse({"a": 1}) == 'data: {"a":1}\n\n'
    assert sse({"a": 1}, event="ping") == 'event: ping\ndata: {"a":1}\n\n'


def test_openai_stream_chunks_and_done(client: TestClient, auth_headers: dict[str, str]) -> None:
    response = openai_stream(client, auth_headers)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    items = records(response.text)
    assert items[-1] == (None, "[DONE]")
    chunks = [json.loads(data) for _, data in items[:-1]]
    assert all(c["object"] == "chat.completion.chunk" for c in chunks)
    assert len({c["id"] for c in chunks}) == 1  # one id for the whole stream
    assert chunks[0]["choices"][0]["delta"]["role"] == "assistant"
    text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)
    assert text == "Mock reply to: where is my order"
    assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
    assert all("usage" not in c for c in chunks)  # not requested


def test_openai_stream_usage_chunk_when_requested(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    response = openai_stream(client, auth_headers, stream_options={"include_usage": True})
    usage_chunk = json.loads(records(response.text)[-2][1])
    assert usage_chunk["choices"] == []
    assert usage_chunk["usage"] == {"prompt_tokens": 4, "completion_tokens": 7, "total_tokens": 11}


def test_anthropic_stream_event_sequence(client: TestClient, auth_headers: dict[str, str]) -> None:
    response = anthropic_stream(client, auth_headers)
    assert response.status_code == 200
    items = records(response.text)
    events = [event for event, _ in items]
    assert events[:2] == ["message_start", "content_block_start"]
    assert events[-3:] == ["content_block_stop", "message_delta", "message_stop"]
    assert set(events[2:-3]) == {"content_block_delta"}
    for event, data in items:
        assert json.loads(data)["type"] == event  # the data repeats its event type
    start = json.loads(items[0][1])["message"]
    assert start["id"].startswith("msg_")
    assert start["model"] == "mock"
    delta = json.loads(items[-2][1])
    assert delta["delta"]["stop_reason"] == "end_turn"
    assert delta["usage"] == {"input_tokens": 4, "output_tokens": 7}


def test_stream_text_matches_non_stream(client: TestClient, auth_headers: dict[str, str]) -> None:
    body = {"model": "mock", "max_tokens": 100, "messages": MESSAGES}
    whole = client.post(ANTHROPIC, json=body, headers=auth_headers).json()["content"][0]["text"]
    items = records(anthropic_stream(client, auth_headers).text)
    deltas = [json.loads(d)["delta"]["text"] for e, d in items if e == "content_block_delta"]
    assert "".join(deltas) == whole


@pytest.mark.parametrize("url", [OPENAI, ANTHROPIC])
def test_stream_error_before_first_event_is_http_error(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str], url: str
) -> None:
    client = make_client(ProviderRouter({"mock": FailAfter(good=0)}))
    body = {"model": "mock", "max_tokens": 100, "messages": MESSAGES, "stream": True}
    response = client.post(url, json=body, headers=auth_headers)
    assert response.status_code == 502
    assert response.headers["content-type"] == "application/json"


def test_stream_error_mid_stream_emits_error_event(
    make_client: Callable[..., TestClient], auth_headers: dict[str, str]
) -> None:
    client = make_client(ProviderRouter({"mock": FailAfter(good=2)}))

    anthropic = records(anthropic_stream(client, auth_headers).text)
    assert anthropic[-1][0] == "error"
    assert json.loads(anthropic[-1][1])["error"]["type"] == "api_error"
    assert "message_stop" not in [event for event, _ in anthropic]

    openai = records(openai_stream(client, auth_headers).text)
    assert "error" in json.loads(openai[-1][1])
    assert (None, "[DONE]") not in openai  # a cut-off answer must not look complete


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_prime_closes_source() -> None:
    closed = False

    async def source() -> AsyncIterator[StreamEvent]:
        nonlocal closed
        try:
            yield TextDelta("a")
            yield TextDelta("b")
        finally:
            closed = True

    primed = await prime(source())
    assert await anext(primed) == TextDelta("a")
    await primed.aclose()  # e.g. the client disconnected
    assert closed


@pytest.mark.anyio
async def test_prime_empty_stream_is_provider_error() -> None:
    async def empty() -> AsyncIterator[StreamEvent]:
        return
        yield  # pragma: no cover

    with pytest.raises(ProviderError):
        await prime(empty())
