"""The mock provider calls tools deterministically, so tool flows need no API key."""

import anyio

from agent_doorway.providers.base import (
    ChatRequest,
    Message,
    StreamEnd,
    StreamEvent,
    StreamStart,
    ToolCall,
    ToolCallEvent,
    ToolDef,
    ToolResult,
)
from agent_doorway.providers.mock import MockProvider

LOOKUP = ToolDef("orders__lookup", "Find an order", {"type": "object"})


def request(*messages: Message, tools: tuple[ToolDef, ...] = (LOOKUP,)) -> ChatRequest:
    return ChatRequest(model="mock", messages=messages, max_tokens=50, tools=tools)


def ask(text: str, tools: tuple[ToolDef, ...] = (LOOKUP,)) -> ChatRequest:
    return request(Message("user", text), tools=tools)


def test_mock_calls_declared_tool_from_marker() -> None:
    marker = 'Where is it? /tool orders__lookup {"order_id": "KO-100234"}'
    response = anyio.run(MockProvider().complete, ask(marker))
    assert response.text == ""
    assert response.stop_reason == "tool_use"
    assert response.tool_calls == (
        ToolCall("call_mock_1", "orders__lookup", {"order_id": "KO-100234"}),
    )


def test_mock_stream_emits_tool_call_event_then_end() -> None:
    async def collect() -> list[StreamEvent]:
        marker = '/tool orders__lookup {"order_id": "KO-1"}'
        return [event async for event in MockProvider().stream(ask(marker))]

    start, *events = anyio.run(collect)
    assert isinstance(start, StreamStart)  # the input count comes first
    assert len(events) == 2
    assert events[0] == ToolCallEvent(
        ToolCall("call_mock_1", "orders__lookup", {"order_id": "KO-1"})
    )
    assert isinstance(events[1], StreamEnd)
    assert events[1].stop_reason == "tool_use"


def test_mock_ignores_marker_without_declared_tools() -> None:
    marker = '/tool orders__lookup {"order_id": "KO-1"}'
    response = anyio.run(MockProvider().complete, ask(marker, tools=()))
    assert response.tool_calls == ()
    assert response.stop_reason == "end_turn"
    assert response.text.startswith("Mock reply to: /tool")


def test_mock_ignores_marker_for_undeclared_tool_name() -> None:
    # The mock only calls tools it was given, like a well-behaved model.
    response = anyio.run(MockProvider().complete, ask('/tool refunds__issue {"amount": 5}'))
    assert response.tool_calls == ()


def test_mock_replies_to_tool_results() -> None:
    call = ToolCall("call_mock_1", "orders__lookup", {"order_id": "KO-1"})
    history = request(
        Message("user", '/tool orders__lookup {"order_id": "KO-1"}'),
        Message("assistant", "", tool_calls=(call,)),
        Message("user", "", tool_results=(ToolResult("call_mock_1", "shipped on Monday"),)),
    )
    response = anyio.run(MockProvider().complete, history)
    assert response.text == "Mock reply to tool results: shipped on Monday"
    assert response.stop_reason == "end_turn"


def test_mock_tool_marker_bad_json_is_plain_text() -> None:
    for marker in ["/tool orders__lookup {not json", "/tool orders__lookup [1, 2]"]:
        response = anyio.run(MockProvider().complete, ask(marker))
        assert response.tool_calls == ()
        assert response.text.startswith("Mock reply to:")
