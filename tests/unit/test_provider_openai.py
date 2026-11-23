"""OpenAI-compatible adapter against a fake HTTP transport: no network, no key."""

import json
from collections.abc import Callable

import httpx2
import pytest

from agent_doorway.providers.base import (
    ChatRequest,
    Message,
    ProviderError,
    StreamEnd,
    TextDelta,
    Usage,
)
from agent_doorway.providers.openai_compat import OpenAICompatProvider

pytestmark = pytest.mark.anyio
KEY = "sk-test-0123456789"  # gitleaks:allow (fake key, tests only)
BASE = "http://llm.test/v1"
REQUEST = ChatRequest(
    model="gpt-test",
    messages=(Message("user", "where is my order"), Message("assistant", "Which one?")),
    max_tokens=50,
    system="Be brief.",
)


def completion(finish_reason: str = "stop") -> dict[str, object]:
    return {
        "id": "chatcmpl-upstream",
        "object": "chat.completion",
        "model": "gpt-test-2026",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "It ships tomorrow."},
                "finish_reason": finish_reason,
            }
        ],
        "usage": {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13},
    }


def chunk(delta: dict[str, str], finish: str | None = None) -> str:
    body = {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    return f"data: {json.dumps(body)}\n\n"


USAGE = {"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 4}}
STREAM = (
    chunk({"role": "assistant", "content": ""})
    + chunk({"content": "It ships"})
    + chunk({"content": " tomorrow."})
    + chunk({}, "length")
    + f"data: {json.dumps(USAGE)}\n\n"
    + "data: [DONE]\n\n"
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def provider(
    handler: Callable[[httpx2.Request], httpx2.Response], api_key: str | None = KEY
) -> OpenAICompatProvider:
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    return OpenAICompatProvider(base_url=BASE, api_key=api_key, client=client, timeout_seconds=5)


async def test_complete_sends_body_and_auth() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json=completion())

    await provider(handler).complete(REQUEST)
    request = seen[0]
    assert str(request.url) == "http://llm.test/v1/chat/completions"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert json.loads(request.content) == {
        "model": "gpt-test",
        "max_tokens": 50,
        "messages": [
            {"role": "system", "content": "Be brief."},
            {"role": "user", "content": "where is my order"},
            {"role": "assistant", "content": "Which one?"},
        ],
    }


async def test_no_auth_header_without_key() -> None:
    # Local servers (Ollama, vLLM without auth) need no key, so none is sent.
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json=completion())

    await provider(handler, api_key=None).complete(REQUEST)
    assert "authorization" not in seen[0].headers


@pytest.mark.parametrize(("finish", "expected"), [("stop", "end_turn"), ("length", "max_tokens")])
async def test_complete_maps_finish_reason(finish: str, expected: str) -> None:
    p = provider(lambda _: httpx2.Response(200, json=completion(finish)))
    response = await p.complete(REQUEST)
    assert response.text == "It ships tomorrow."
    assert response.stop_reason == expected
    assert response.usage == Usage(input_tokens=9, output_tokens=4)
    assert response.model == "gpt-test-2026"


async def test_stream_collects_deltas_and_usage() -> None:
    seen: list[dict[str, object]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(json.loads(request.content))
        return httpx2.Response(200, text=STREAM, headers={"content-type": "text/event-stream"})

    events = [event async for event in provider(handler).stream(REQUEST)]
    assert seen[0]["stream"] is True
    assert seen[0]["stream_options"] == {"include_usage": True}
    assert events == [
        TextDelta("It ships"),
        TextDelta(" tomorrow."),
        StreamEnd(stop_reason="max_tokens", usage=Usage(input_tokens=9, output_tokens=4)),
    ]


async def test_stream_without_done_is_error() -> None:
    cut = chunk({"content": "It ships"})
    p = provider(lambda _: httpx2.Response(200, text=cut))
    with pytest.raises(ProviderError) as info:
        _ = [event async for event in p.stream(REQUEST)]
    assert info.value.retryable


@pytest.mark.parametrize(("status", "retryable"), [(400, False), (429, True), (503, True)])
async def test_http_error_maps_to_provider_error(status: int, retryable: bool) -> None:
    body = {"error": {"message": f"upstream said {status} to {KEY}", "type": "x"}}
    p = provider(lambda _: httpx2.Response(status, json=body))
    with pytest.raises(ProviderError) as info:
        await p.complete(REQUEST)
    assert info.value.status == status
    assert info.value.retryable is retryable
    assert info.value.message == f"upstream said {status} to [redacted]"


async def test_connect_error_is_retryable() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused", request=request)

    with pytest.raises(ProviderError) as info:
        _ = [event async for event in provider(handler).stream(REQUEST)]
    assert (info.value.status, info.value.retryable, info.value.message) == (
        None,
        True,
        "ConnectError",
    )


async def test_error_chunk_mid_stream_is_error() -> None:
    # vLLM (and OpenAI) can send an error object inside the stream and then [DONE].
    error = {"error": {"message": "engine failed", "type": "server_error"}}
    body = chunk({"content": "It"}) + f"data: {json.dumps(error)}\n\n" + "data: [DONE]\n\n"
    p = provider(lambda _: httpx2.Response(200, text=body))
    events: list[object] = []
    with pytest.raises(ProviderError) as info:
        async for event in p.stream(REQUEST):
            events.append(event)
    assert events == [TextDelta("It")]
    assert info.value.message == "engine failed"
    assert info.value.retryable


async def test_malformed_response_is_provider_error() -> None:
    p = provider(lambda _: httpx2.Response(200, text="<html>Welcome</html>"))
    with pytest.raises(ProviderError) as info:
        await p.complete(REQUEST)
    assert info.value.message == "malformed upstream response"


async def test_malformed_stream_chunk_is_provider_error() -> None:
    p = provider(lambda _: httpx2.Response(200, text="data: {not json\n\n"))
    with pytest.raises(ProviderError) as info:
        _ = [event async for event in p.stream(REQUEST)]
    assert info.value.message == "malformed upstream response"
