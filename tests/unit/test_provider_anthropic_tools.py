"""The Anthropic adapter passes tools through, against a fake HTTP transport: no network, no key."""

import json
from collections.abc import Callable
from typing import Any

import httpx2
import pytest

from agent_doorway.providers.anthropic import AnthropicProvider
from agent_doorway.providers.base import (
    ChatRequest,
    Message,
    ProviderError,
    StreamEnd,
    StreamEvent,
    StreamStart,
    TextDelta,
    ToolCall,
    ToolCallEvent,
    ToolChoice,
    ToolDef,
    ToolResult,
)

pytestmark = pytest.mark.anyio
KEY = "sk-ant-test-0123456789"  # gitleaks:allow (fake key, tests only)
SCHEMA = {"type": "object", "properties": {"order_id": {"type": "string"}}}
LOOKUP = ToolDef("orders__lookup", "Find an order", SCHEMA)
CALL = ToolCall("toolu_1", "orders__lookup", {"order_id": "KO-1"})
REQUEST = ChatRequest(
    model="claude-sonnet-5-5",
    messages=(
        Message("user", "Where is KO-1?"),
        Message("assistant", "Checking.", tool_calls=(CALL,)),
        Message("user", "Thanks", tool_results=(ToolResult("toolu_1", "shipped", is_error=False),)),
    ),
    max_tokens=200,
    tools=(LOOKUP, ToolDef("ping", None, {"type": "object"})),
    tool_choice=ToolChoice("tool", "orders__lookup"),
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def provider(handler: Callable[[httpx2.Request], httpx2.Response]) -> AnthropicProvider:
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    return AnthropicProvider(
        api_key=KEY, base_url="https://api.anthropic.test", client=client, timeout_seconds=5
    )


def sse(*events: tuple[str, dict[str, Any]]) -> str:
    return "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events)


START = (
    "message_start",
    {"type": "message_start", "message": {"usage": {"input_tokens": 9, "output_tokens": 1}}},
)
DELTA_END = (
    "message_delta",
    {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 20}},
)
STOP = ("message_stop", {"type": "message_stop"})


def tool_block(index: int, block_id: str, *parts: str) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = [
        (
            "content_block_start",
            {
                "type": "content_block_start",
                "index": index,
                "content_block": {
                    "type": "tool_use",
                    "id": block_id,
                    "name": "orders__lookup",
                    "input": {},
                },
            },
        ),
    ]
    events += [
        (
            "content_block_delta",
            {
                "type": "content_block_delta",
                "index": index,
                "delta": {"type": "input_json_delta", "partial_json": part},
            },
        )
        for part in parts
    ]
    events.append(("content_block_stop", {"type": "content_block_stop", "index": index}))
    return events


async def collect(body: str) -> list[StreamEvent]:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, text=body, headers={"content-type": "text/event-stream"})

    start, *events = [event async for event in provider(handler).stream(REQUEST)]
    assert isinstance(start, StreamStart)  # the input count comes before the first content
    return events


async def test_payload_includes_tools_and_blocks() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(json.loads(request.content))
        body = {"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                "usage": {"input_tokens": 1, "output_tokens": 1}}  # fmt: skip
        return httpx2.Response(200, json=body)

    await provider(handler).complete(REQUEST)
    payload = seen[0]
    assert payload["tools"] == [
        {"name": "orders__lookup", "description": "Find an order", "input_schema": SCHEMA},
        {"name": "ping", "input_schema": {"type": "object"}},
    ]
    assert payload["tool_choice"] == {"type": "tool", "name": "orders__lookup"}
    use = {"type": "tool_use", "id": "toolu_1", "name": "orders__lookup", "input": CALL.arguments}
    result = {"type": "tool_result", "tool_use_id": "toolu_1", "content": "shipped"}
    assert payload["messages"] == [
        {"role": "user", "content": "Where is KO-1?"},
        {"role": "assistant", "content": [{"type": "text", "text": "Checking."}, use]},
        {
            "role": "user",
            "content": [{**result, "is_error": False}, {"type": "text", "text": "Thanks"}],
        },
    ]


async def test_complete_parses_tool_use() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        body = {
            "model": "claude-sonnet-5-5",
            "content": [
                {"type": "text", "text": "Checking."},
                {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "orders__lookup",
                    "input": {"order_id": "KO-1"},
                },
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 9, "output_tokens": 20},
        }
        return httpx2.Response(200, json=body)

    response = await provider(handler).complete(REQUEST)
    assert response.text == "Checking."
    assert response.tool_calls == (CALL,)
    assert response.stop_reason == "tool_use"


async def test_stream_assembles_tool_call() -> None:
    body = sse(START, *tool_block(0, "toolu_1", '{"order', '_id": "K', 'O-1"}'), DELTA_END, STOP)
    events = await collect(body)
    assert events[0] == ToolCallEvent(CALL)
    assert isinstance(events[1], StreamEnd)
    assert events[1].stop_reason == "tool_use"


async def test_stream_parallel_tool_calls_assembled() -> None:
    def event(kind: str, **data: Any) -> tuple[str, dict[str, Any]]:
        return kind, {"type": kind, "index": 0, **data}

    text = [
        event("content_block_start", content_block={"type": "text", "text": ""}),
        event("content_block_delta", delta={"type": "text_delta", "text": "Both:"}),
        event("content_block_stop"),
    ]
    body = sse(
        START,
        *text,
        *tool_block(1, "toolu_1", '{"order_id": "KO-1"}'),
        *tool_block(2, "toolu_2", "", '{"order_id": "KO-2"}'),
        DELTA_END,
        STOP,
    )
    events = await collect(body)
    assert events[0] == TextDelta("Both:")
    assert events[1] == ToolCallEvent(CALL)
    assert events[2] == ToolCallEvent(ToolCall("toolu_2", "orders__lookup", {"order_id": "KO-2"}))
    assert isinstance(events[3], StreamEnd)


async def test_stream_empty_tool_input_is_empty_object() -> None:
    events = await collect(sse(START, *tool_block(0, "toolu_1"), DELTA_END, STOP))
    assert events[0] == ToolCallEvent(ToolCall("toolu_1", "orders__lookup", {}))


async def test_stream_cut_inside_tool_call_is_retryable_error() -> None:
    cut = sse(START, *tool_block(0, "toolu_1", '{"order_id": "K')[:2])  # no block stop, no end
    with pytest.raises(ProviderError) as info:
        await collect(cut)
    assert info.value.retryable


async def test_stream_bad_tool_json_not_retryable() -> None:
    body = sse(START, *tool_block(0, "toolu_1", '{"order_id": '), DELTA_END, STOP)
    with pytest.raises(ProviderError) as info:
        await collect(body)
    assert not info.value.retryable
    assert "tool input" in info.value.message
