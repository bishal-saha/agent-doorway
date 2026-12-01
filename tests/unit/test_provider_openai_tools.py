"""The OpenAI-compatible adapter passes tools through, against a fake HTTP transport."""

import json
from collections.abc import Callable
from typing import Any

import httpx2
import pytest

from agent_doorway.providers.base import (
    ChatRequest,
    Message,
    ProviderError,
    StreamEnd,
    StreamEvent,
    TextDelta,
    ToolCall,
    ToolCallEvent,
    ToolChoice,
    ToolDef,
    ToolResult,
)
from agent_doorway.providers.openai_compat import OpenAICompatProvider

pytestmark = pytest.mark.anyio
KEY = "sk-test-0123456789"  # gitleaks:allow (fake key, tests only)
SCHEMA = {"type": "object", "properties": {"order_id": {"type": "string"}}}
CALL = ToolCall("call_1", "orders__lookup", {"order_id": "KO-1"})
REQUEST = ChatRequest(
    model="gpt-5",
    messages=(
        Message("user", "Where is KO-1?"),
        Message("assistant", "", tool_calls=(CALL,)),
        Message("user", "Thanks", tool_results=(ToolResult("call_1", "shipped"),)),
    ),
    max_tokens=200,
    system="Be brief.",
    tools=(ToolDef("orders__lookup", "Find an order", SCHEMA), ToolDef("ping", None, SCHEMA)),
)
OK = {
    "model": "gpt-5",
    "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def provider(handler: Callable[[httpx2.Request], httpx2.Response]) -> OpenAICompatProvider:
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    return OpenAICompatProvider("https://openai.test/v1", KEY, client, timeout_seconds=5)


async def payload_for(request: ChatRequest) -> dict[str, Any]:
    seen: list[dict[str, Any]] = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        seen.append(json.loads(req.content))
        return httpx2.Response(200, json=OK)

    await provider(handler).complete(request)
    return seen[0]


def chunk(**delta: Any) -> dict[str, Any]:
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]}


def fragment(index: int, arguments: str, call_id: str | None = None) -> dict[str, Any]:
    call: dict[str, Any] = {"index": index, "function": {"arguments": arguments}}
    if call_id is not None:
        call.update(id=call_id, type="function")
        call["function"]["name"] = "orders__lookup"
    return chunk(tool_calls=[call])


FINISH = {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}
USAGE = {"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 20}}


def sse(*items: dict[str, Any] | str) -> str:
    return "".join(f"data: {i if isinstance(i, str) else json.dumps(i)}\n\n" for i in items)


async def collect(body: str) -> list[StreamEvent]:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, text=body, headers={"content-type": "text/event-stream"})

    return [event async for event in provider(handler).stream(REQUEST)]


async def test_payload_includes_tools_and_tool_messages() -> None:
    payload = await payload_for(REQUEST)
    assert payload["tools"] == [
        {
            "type": "function",
            "function": {
                "name": "orders__lookup",
                "description": "Find an order",
                "parameters": SCHEMA,
            },
        },
        {"type": "function", "function": {"name": "ping", "parameters": SCHEMA}},
    ]
    assert payload["messages"] == [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": "Where is KO-1?"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "orders__lookup", "arguments": '{"order_id":"KO-1"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "shipped"},
        {"role": "user", "content": "Thanks"},
    ]
    assert "tool_choice" not in payload


@pytest.mark.parametrize(
    ("choice", "wire"),
    [
        (ToolChoice("auto"), "auto"),
        (ToolChoice("none"), "none"),
        (ToolChoice("any"), "required"),
        (
            ToolChoice("tool", "orders__lookup"),
            {"type": "function", "function": {"name": "orders__lookup"}},
        ),
    ],
)
async def test_tool_choice_mapping(choice: ToolChoice, wire: Any) -> None:
    payload = await payload_for(
        ChatRequest("gpt-5", REQUEST.messages, 10, tools=REQUEST.tools, tool_choice=choice)
    )
    assert payload["tool_choice"] == wire


async def test_complete_parses_tool_calls() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        message = {
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "orders__lookup", "arguments": '{"order_id": "KO-1"}'},
                }
            ],
        }
        body = {**OK, "choices": [{"message": message, "finish_reason": "tool_calls"}]}
        return httpx2.Response(200, json=body)

    response = await provider(handler).complete(REQUEST)
    assert response.text == ""
    assert response.tool_calls == (CALL,)
    assert response.stop_reason == "tool_use"


async def test_stream_parallel_tool_calls_assembled() -> None:
    body = sse(
        chunk(role="assistant", content="Both:"),
        fragment(0, '{"order', "call_1"),
        fragment(1, "", "call_2"),
        fragment(0, '_id": "KO-1"}'),
        fragment(1, '{"order_id": "KO-2"}'),
        FINISH,
        USAGE,
        "[DONE]",
    )
    events = await collect(body)
    assert events[0] == TextDelta("Both:")
    assert events[1] == ToolCallEvent(CALL)
    assert events[2] == ToolCallEvent(ToolCall("call_2", "orders__lookup", {"order_id": "KO-2"}))
    assert isinstance(events[3], StreamEnd)
    assert events[3].stop_reason == "tool_use"
    assert events[3].usage.output_tokens == 20


async def test_stream_cut_inside_tool_call_is_retryable_error() -> None:
    with pytest.raises(ProviderError) as info:
        await collect(sse(fragment(0, '{"order_id": "K', "call_1")))
    assert info.value.retryable


async def test_stream_bad_tool_json_not_retryable() -> None:
    with pytest.raises(ProviderError) as info:
        await collect(sse(fragment(0, '{"order_id": ', "call_1"), FINISH, "[DONE]"))
    assert not info.value.retryable
    assert "tool" in info.value.message


async def test_tool_calls_imply_tool_use_even_with_stop() -> None:
    # Some OpenAI-compatible servers (vLLM, Ollama parsers) finish a tool call with "stop".
    stop = {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
    events = await collect(sse(fragment(0, '{"order_id": "KO-1"}', "call_1"), stop, "[DONE]"))
    assert events[-1] == StreamEnd("tool_use", events[-1].usage)  # type: ignore[union-attr]
    no_finish = await collect(sse(fragment(0, '{"order_id": "KO-1"}', "call_1"), "[DONE]"))
    assert isinstance(no_finish[-1], StreamEnd) and no_finish[-1].stop_reason == "tool_use"

    def handler(request: httpx2.Request) -> httpx2.Response:
        call = {
            "id": "call_1",
            "type": "function",
            "function": {"name": "orders__lookup", "arguments": "{}"},
        }
        body = {
            **OK,
            "choices": [
                {"message": {"content": None, "tool_calls": [call]}, "finish_reason": "stop"}
            ],
        }
        return httpx2.Response(200, json=body)

    assert (await provider(handler).complete(REQUEST)).stop_reason == "tool_use"
