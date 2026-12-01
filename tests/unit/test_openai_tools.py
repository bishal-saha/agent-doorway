"""Tool calling on POST /v1/chat/completions (OpenAI wire format)."""

import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agent_doorway.providers.base import (
    ChatRequest,
    ChatResponse,
    Message,
    StreamEnd,
    StreamEvent,
    TextDelta,
    ToolCall,
    ToolCallEvent,
    ToolChoice,
    ToolDef,
    ToolResult,
    Usage,
)
from agent_doorway.providers.mock import MockProvider
from agent_doorway.providers.router import ProviderRouter

CHAT = "/v1/chat/completions"
SCHEMA = {
    "type": "object",
    "properties": {"order_id": {"type": "string"}},
    "required": ["order_id"],
}
LOOKUP = {
    "type": "function",
    "function": {"name": "orders__lookup", "description": "Find an order", "parameters": SCHEMA},
}
ASK = {"role": "user", "content": 'Where is KO-1? /tool orders__lookup {"order_id": "KO-1"}'}
CALL = {
    "id": "call_mock_1",
    "type": "function",
    "function": {"name": "orders__lookup", "arguments": '{"order_id":"KO-1"}'},
}

MakeClient = Callable[..., TestClient]


class RecordingProvider(MockProvider):
    def __init__(self) -> None:
        self.seen: list[ChatRequest] = []

    async def complete(self, request: ChatRequest) -> ChatResponse:
        self.seen.append(request)
        return await super().complete(request)


class ScriptedProvider:
    """Streams exactly the events it is given."""

    name = "mock"

    def __init__(self, events: list[StreamEvent]) -> None:
        self.events = events

    async def complete(self, request: ChatRequest) -> ChatResponse:
        raise NotImplementedError

    async def stream(self, request: ChatRequest) -> AsyncIterator[StreamEvent]:
        for event in self.events:
            yield event


def post(client: TestClient, headers: dict[str, str], **body: Any) -> Any:
    payload = {"model": "mock", "messages": [ASK], "tools": [LOOKUP], **body}
    return client.post(CHAT, json=payload, headers=headers)


def chunks(text: str) -> list[dict[str, Any]]:
    lines = [line[6:] for line in text.splitlines() if line.startswith("data: ")]
    return [json.loads(line) for line in lines if line != "[DONE]"]


@pytest.mark.parametrize(
    ("wire", "canonical"),
    [
        ("auto", ToolChoice("auto")),
        ("none", ToolChoice("none")),
        ("required", ToolChoice("any")),
        (
            {"type": "function", "function": {"name": "orders__lookup"}},
            ToolChoice("tool", "orders__lookup"),
        ),
    ],
)
def test_tools_and_tool_choice_reach_provider(
    make_client: MakeClient, auth_headers: dict[str, str], wire: Any, canonical: ToolChoice
) -> None:
    provider = RecordingProvider()
    client = make_client(ProviderRouter({"mock": provider}))
    assert post(client, auth_headers, tool_choice=wire).status_code == 200
    sent = provider.seen[0]
    assert sent.tools == (ToolDef("orders__lookup", "Find an order", SCHEMA),)
    assert sent.tool_choice == canonical


def test_tool_without_parameters_gets_empty_object_schema(
    make_client: MakeClient, auth_headers: dict[str, str]
) -> None:
    provider = RecordingProvider()
    client = make_client(ProviderRouter({"mock": provider}))
    bare = {"type": "function", "function": {"name": "ping"}}
    assert post(client, auth_headers, tools=[bare]).status_code == 200
    assert provider.seen[0].tools == (ToolDef("ping", None, {"type": "object", "properties": {}}),)


def test_tool_call_response_shape(client: TestClient, auth_headers: dict[str, str]) -> None:
    response = post(client, auth_headers)
    assert response.status_code == 200
    choice = response.json()["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    assert choice["message"] == {"role": "assistant", "content": None, "tool_calls": [CALL]}


def test_tool_results_round_trip(make_client: MakeClient, auth_headers: dict[str, str]) -> None:
    provider = RecordingProvider()
    client = make_client(ProviderRouter({"mock": provider}))
    messages = [
        ASK,
        {"role": "assistant", "content": None, "tool_calls": [CALL]},
        {"role": "tool", "tool_call_id": "call_mock_1", "content": "shipped on Monday"},
    ]
    response = post(client, auth_headers, messages=messages)
    assert response.status_code == 200
    reply = response.json()["choices"][0]["message"]["content"]
    assert reply == "Mock reply to tool results: shipped on Monday"
    sent = provider.seen[0].messages
    assert sent[1] == Message(
        "assistant",
        "",
        tool_calls=(ToolCall("call_mock_1", "orders__lookup", {"order_id": "KO-1"}),),
    )
    assert sent[2] == Message(
        "user", "", tool_results=(ToolResult("call_mock_1", "shipped on Monday"),)
    )


def test_consecutive_tool_messages_become_one_turn(
    make_client: MakeClient, auth_headers: dict[str, str]
) -> None:
    provider = RecordingProvider()
    client = make_client(ProviderRouter({"mock": provider}))
    second = {**CALL, "id": "call_2"}
    messages = [
        ASK,
        {"role": "assistant", "content": "Checking both.", "tool_calls": [CALL, second]},
        {"role": "tool", "tool_call_id": "call_mock_1", "content": "shipped"},
        {"role": "tool", "tool_call_id": "call_2", "content": [{"type": "text", "text": "late"}]},
    ]
    assert post(client, auth_headers, messages=messages).status_code == 200
    sent = provider.seen[0].messages
    assert len(sent) == 3
    assert sent[1].content == "Checking both."
    assert sent[2].tool_results == (
        ToolResult("call_mock_1", "shipped"),
        ToolResult("call_2", "late"),
    )


def test_stream_tool_call_chunk(client: TestClient, auth_headers: dict[str, str]) -> None:
    response = post(client, auth_headers, stream=True)
    assert response.status_code == 200
    data = chunks(response.text)
    tool_deltas = [
        c["choices"][0]["delta"]["tool_calls"]
        for c in data
        if c["choices"] and "tool_calls" in c["choices"][0]["delta"]
    ]
    assert tool_deltas == [[{"index": 0, **CALL}]]
    assert data[-1]["choices"][0]["finish_reason"] == "tool_calls"
    assert response.text.rstrip().endswith("data: [DONE]")


def test_stream_text_then_tool_call(make_client: MakeClient, auth_headers: dict[str, str]) -> None:
    first = ToolCall("call_a", "orders__lookup", {"order_id": "KO-1"})
    second = ToolCall("call_b", "orders__lookup", {"order_id": "KO-2"})
    events: list[StreamEvent] = [
        TextDelta("Let me"),
        TextDelta(" check."),
        ToolCallEvent(first),
        ToolCallEvent(second),
        StreamEnd("tool_use", Usage(5, 9)),
    ]
    client = make_client(ProviderRouter({"mock": ScriptedProvider(events)}))
    data = chunks(post(client, auth_headers, stream=True).text)
    deltas = [c["choices"][0]["delta"] for c in data if c["choices"]]
    texts = [d["content"] for d in deltas if d.get("content")]
    calls = [d["tool_calls"][0] for d in deltas if "tool_calls" in d]
    assert texts == ["Let me", " check."]
    assert [(c["index"], c["id"]) for c in calls] == [(0, "call_a"), (1, "call_b")]
    assert json.loads(calls[1]["function"]["arguments"]) == {"order_id": "KO-2"}
    first_tool = next(i for i, d in enumerate(deltas) if "tool_calls" in d)
    last_text = max(i for i, d in enumerate(deltas) if d.get("content"))
    assert last_text < first_tool


@pytest.mark.parametrize("arguments", ["{not json", "[1, 2]", '"a string"'])
def test_tool_arguments_not_json_400(
    client: TestClient, auth_headers: dict[str, str], arguments: str
) -> None:
    bad = {**CALL, "function": {"name": "orders__lookup", "arguments": arguments}}
    messages = [ASK, {"role": "assistant", "content": None, "tool_calls": [bad]}]
    response = post(client, auth_headers, messages=messages)
    assert response.status_code == 400
    message = response.json()["error"]["message"]
    assert message.startswith("messages[1].tool_calls[0].function.arguments")
    assert arguments not in message


@pytest.mark.parametrize(
    "messages",
    [
        [{"role": "tool", "tool_call_id": "call_mock_1", "content": "shipped"}, ASK],
        [
            ASK,
            {"role": "assistant", "content": None, "tool_calls": [CALL]},
            {"role": "tool", "tool_call_id": "call_unknown", "content": "shipped"},
        ],
        [
            ASK,
            {"role": "assistant", "content": "hi"},
            {"role": "tool", "tool_call_id": "call_mock_1", "content": "x"},
        ],
    ],
    ids=["first-message", "unknown-id", "after-text-only-assistant"],
)
def test_orphan_tool_result_400(
    client: TestClient, auth_headers: dict[str, str], messages: list[dict[str, Any]]
) -> None:
    response = post(client, auth_headers, messages=messages)
    assert response.status_code == 400
    assert "tool_call_id" in response.json()["error"]["message"]


@pytest.mark.parametrize("name", ["orders.lookup", "", "x" * 65, "has space"])
def test_invalid_tool_name_400(client: TestClient, auth_headers: dict[str, str], name: str) -> None:
    tool = {"type": "function", "function": {"name": name, "parameters": SCHEMA}}
    response = post(client, auth_headers, tools=[tool])
    assert response.status_code == 400
    assert "tools[0].function.name" in response.json()["error"]["message"]


def test_invalid_input_schema_400(client: TestClient, auth_headers: dict[str, str]) -> None:
    tool = {"type": "function", "function": {"name": "lookup", "parameters": {"type": "objekt"}}}
    response = post(client, auth_headers, tools=[tool])
    assert response.status_code == 400
    assert response.json()["error"]["message"] == (
        "tools[0].function.parameters: not a valid JSON Schema."
    )


def test_parallel_tool_calls_false_400(client: TestClient, auth_headers: dict[str, str]) -> None:
    assert post(client, auth_headers, parallel_tool_calls=True).status_code == 200
    response = post(client, auth_headers, parallel_tool_calls=False)
    assert response.status_code == 400
    assert "parallel_tool_calls" in response.json()["error"]["message"]


@pytest.mark.parametrize("extra", [{"functions": [{"name": "refund"}]}, {"function_call": "auto"}])
def test_legacy_functions_still_refused(
    client: TestClient, auth_headers: dict[str, str], extra: dict[str, Any]
) -> None:
    response = post(client, auth_headers, **extra)
    assert response.status_code == 400
