import pytest

from agent_doorway.providers.base import (
    ChatRequest,
    ChatResponse,
    Message,
    ToolCall,
    ToolChoice,
    ToolDef,
    ToolResult,
    Usage,
)


def test_message_defaults_keep_text_only_callers_working() -> None:
    message = Message("user", "where is my order")
    assert message.tool_calls == ()
    assert message.tool_results == ()
    request = ChatRequest(model="mock", messages=(message,), max_tokens=10)
    assert request.tools == ()
    assert request.tool_choice is None
    response = ChatResponse("mock", "hi", "end_turn", Usage(1, 1))
    assert response.tool_calls == ()


def test_tool_types_hold_their_fields() -> None:
    tool = ToolDef("orders__lookup", "Find an order", {"type": "object"})
    call = ToolCall("call_1", "orders__lookup", {"order_id": "KO-100234"})
    result = ToolResult("call_1", "shipped")
    assistant = Message("assistant", "", tool_calls=(call,))
    user = Message("user", "", tool_results=(result,))
    assert (tool.name, call.arguments["order_id"], result.is_error) == (
        "orders__lookup",
        "KO-100234",
        False,
    )
    assert assistant.tool_calls[0] is call
    assert user.tool_results[0] is result


def test_tool_choice_named_requires_name() -> None:
    with pytest.raises(ValueError):
        ToolChoice("tool")
    assert ToolChoice("tool", "orders__lookup").name == "orders__lookup"


def test_tool_choice_other_modes_take_no_name() -> None:
    assert ToolChoice("auto").name is None
    with pytest.raises(ValueError):
        ToolChoice("auto", "orders__lookup")
