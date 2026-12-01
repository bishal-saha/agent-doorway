"""Anthropic adapter against a fake HTTP transport: no network, no key."""

import json
from collections.abc import Callable

import httpx2
import pytest

from agent_doorway.providers.anthropic import AnthropicProvider
from agent_doorway.providers.base import (
    ChatRequest,
    Message,
    ProviderError,
    StreamEnd,
    StreamStart,
    TextDelta,
    Usage,
)

pytestmark = pytest.mark.anyio
KEY = "sk-ant-test-0123456789"  # gitleaks:allow (fake key, tests only)
REQUEST = ChatRequest(
    model="claude-sonnet-5-5",
    messages=(Message("user", "where is my order"),),
    max_tokens=200,
    system="Be brief.",
    temperature=0.2,
)

MESSAGE = {
    "id": "msg_upstream",
    "type": "message",
    "role": "assistant",
    "model": "claude-sonnet-5-5",
    "content": [{"type": "text", "text": "It ships "}, {"type": "text", "text": "tomorrow."}],
    "stop_reason": "end_turn",
    "stop_sequence": None,
    "usage": {"input_tokens": 12, "output_tokens": 5},
}

STREAM = "".join(
    f"event: {name}\ndata: {json.dumps(data)}\n\n"
    for name, data in [
        ("message_start", {"type": "message_start", "message": {**MESSAGE, "content": [],
                           "usage": {"input_tokens": 12, "output_tokens": 1}}}),
        ("content_block_start", {"type": "content_block_start", "index": 0,
                                 "content_block": {"type": "text", "text": ""}}),
        ("ping", {"type": "ping"}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                 "delta": {"type": "text_delta", "text": "It ships"}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                 "delta": {"type": "text_delta", "text": " tomorrow."}}),
        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "max_tokens"},
                           "usage": {"output_tokens": 5}}),
        ("message_stop", {"type": "message_stop"}),
    ]
)  # fmt: skip


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def provider(handler: Callable[[httpx2.Request], httpx2.Response]) -> AnthropicProvider:
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    return AnthropicProvider(
        api_key=KEY, base_url="https://api.anthropic.test", client=client, timeout_seconds=5
    )


async def test_complete_sends_headers_and_body() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json=MESSAGE)

    await provider(handler).complete(REQUEST)
    request = seen[0]
    assert str(request.url) == "https://api.anthropic.test/v1/messages"
    assert request.headers["x-api-key"] == KEY
    assert request.headers["anthropic-version"] == "2023-06-01"
    assert json.loads(request.content) == {
        "model": "claude-sonnet-5-5",
        "max_tokens": 200,
        "messages": [{"role": "user", "content": "where is my order"}],
        "system": "Be brief.",
        "temperature": 0.2,
    }


async def test_optional_fields_omitted() -> None:
    seen: list[dict[str, object]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(json.loads(request.content))
        return httpx2.Response(200, json=MESSAGE)

    bare = ChatRequest(model="claude-x", messages=(Message("user", "hi"),), max_tokens=10)
    await provider(handler).complete(bare)
    assert "system" not in seen[0]
    assert "temperature" not in seen[0]


async def test_complete_parses_response() -> None:
    response = await provider(lambda _: httpx2.Response(200, json=MESSAGE)).complete(REQUEST)
    assert response.text == "It ships tomorrow."
    assert response.stop_reason == "end_turn"
    assert response.usage == Usage(input_tokens=12, output_tokens=5)
    assert response.model == "claude-sonnet-5-5"


async def test_stream_parses_events() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        assert json.loads(request.content)["stream"] is True
        return httpx2.Response(200, text=STREAM, headers={"content-type": "text/event-stream"})

    events = [event async for event in provider(handler).stream(REQUEST)]
    # The input count from message_start comes just before the first content, so a stream cut
    # short can still be charged for its input (ADR 0008).
    assert events == [
        StreamStart(input_tokens=12),
        TextDelta("It ships"),
        TextDelta(" tomorrow."),
        StreamEnd(stop_reason="max_tokens", usage=Usage(input_tokens=12, output_tokens=5)),
    ]


async def test_stream_error_event_raises() -> None:
    error = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}
    body = f"event: error\ndata: {json.dumps(error)}\n\n"

    def handler(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, text=body, headers={"content-type": "text/event-stream"})

    with pytest.raises(ProviderError) as info:
        _ = [event async for event in provider(handler).stream(REQUEST)]
    assert info.value.retryable
    assert info.value.message == "Overloaded"


@pytest.mark.parametrize(
    ("status", "retryable"), [(400, False), (401, False), (429, True), (500, True), (529, True)]
)
async def test_http_error_maps_to_provider_error(status: int, retryable: bool) -> None:
    body = {"type": "error", "error": {"type": "x", "message": f"upstream said {status}"}}
    p = provider(lambda _: httpx2.Response(status, json=body))
    with pytest.raises(ProviderError) as info:
        await p.complete(REQUEST)
    assert info.value.status == status
    assert info.value.retryable is retryable
    assert info.value.message == f"upstream said {status}"
    with pytest.raises(ProviderError) as info:
        _ = [event async for event in p.stream(REQUEST)]
    assert info.value.status == status


async def test_non_json_error_body() -> None:
    p = provider(lambda _: httpx2.Response(502, text="<html>Bad gateway</html>"))
    with pytest.raises(ProviderError) as info:
        await p.complete(REQUEST)
    assert info.value.message == "HTTP 502"


async def test_timeout_is_retryable_provider_error() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("timed out", request=request)

    with pytest.raises(ProviderError) as info:
        await provider(handler).complete(REQUEST)
    assert info.value.status is None
    assert info.value.retryable is True
    assert info.value.message == "ReadTimeout"


async def test_error_never_contains_api_key() -> None:
    # Even if an upstream echoes the key back, the error we raise must not carry it.
    body = {"type": "error", "error": {"type": "authentication_error", "message": f"bad key {KEY}"}}
    with pytest.raises(ProviderError) as info:
        await provider(lambda _: httpx2.Response(401, json=body)).complete(REQUEST)
    assert KEY not in str(info.value)
    assert KEY not in info.value.message


async def test_malformed_response_is_provider_error() -> None:
    # E.g. a wrong base URL that answers 200 with an HTML page.
    p = provider(lambda _: httpx2.Response(200, text="<html>Welcome</html>"))
    with pytest.raises(ProviderError) as info:
        await p.complete(REQUEST)
    assert info.value.message == "malformed upstream response"
    assert info.value.retryable is False


@pytest.mark.parametrize(
    "body",
    [
        "event: content_block_delta\ndata: {not json\n\n",
        'event: content_block_delta\ndata: {"type": "content_block_delta", "delta": null}\n\n',
    ],
)
async def test_malformed_stream_is_provider_error(body: str) -> None:
    p = provider(lambda _: httpx2.Response(200, text=body))
    with pytest.raises(ProviderError) as info:
        _ = [event async for event in p.stream(REQUEST)]
    assert info.value.message == "malformed upstream response"
