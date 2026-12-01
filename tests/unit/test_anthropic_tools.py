"""Tool use on POST /v1/messages (Anthropic wire format)."""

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

MESSAGES = "/v1/messages"
SCHEMA = {
    "type": "object",
    "properties": {"order_id": {"type": "string"}},
    "required": ["order_id"],
}
LOOKUP = {"name": "orders__lookup", "description": "Find an order", "input_schema": SCHEMA}
ASK = {"role": "user", "content": 'Where is KO-1? /tool orders__lookup {"order_id": "KO-1"}'}
USE = {
    "type": "tool_use",
    "id": "call_mock_1",
    "name": "orders__lookup",
    "input": {"order_id": "KO-1"},
}

MakeClient = Callable[..., TestClient]


class RecordingProvider(MockProvider):
    def __init__(self) -> None:
        self.seen: list[ChatRequest] = []

    async def complete(self, request: ChatRequest) -> ChatResponse:
        self.seen.append(request)
        return await super().complete(request)


class ScriptedProvider:
    name = "mock"

    def __init__(self, events: list[StreamEvent]) -> None:
        self.events = events

    async def complete(self, request: ChatRequest) -> ChatResponse:
        raise NotImplementedError

    async def stream(self, request: ChatRequest) -> AsyncIterator[StreamEvent]:
        for event in self.events:
            yield event


def post(client: TestClient, headers: dict[str, str], **body: Any) -> Any:
    payload = {"model": "mock", "max_tokens": 100, "messages": [ASK], "tools": [LOOKUP], **body}
    return client.post(MESSAGES, json=payload, headers=headers)


def events_of(text: str) -> list[dict[str, Any]]:
    return [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]


@pytest.mark.parametrize(
    ("wire", "canonical"),
    [
        ({"type": "auto"}, ToolChoice("auto")),
        ({"type": "any"}, ToolChoice("any")),
        ({"type": "none"}, ToolChoice("none")),
        ({"type": "tool", "name": "orders__lookup"}, ToolChoice("tool", "orders__lookup")),
    ],
)
def test_tools_reach_provider(
    make_client: MakeClient, auth_headers: dict[str, str], wire: Any, canonical: ToolChoice
) -> None:
    provider = RecordingProvider()
    client = make_client(ProviderRouter({"mock": provider}))
    assert post(client, auth_headers, tool_choice=wire).status_code == 200
    assert provider.seen[0].tools == (ToolDef("orders__lookup", "Find an order", SCHEMA),)
    assert provider.seen[0].tool_choice == canonical


def test_tool_use_response_shape(client: TestClient, auth_headers: dict[str, str]) -> None:
    response = post(client, auth_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["stop_reason"] == "tool_use"
    assert body["content"] == [USE]  # no empty text block before the tool call


def test_tool_result_round_trip(make_client: MakeClient, auth_headers: dict[str, str]) -> None:
    provider = RecordingProvider()
    client = make_client(ProviderRouter({"mock": provider}))
    result = {"type": "tool_result", "tool_use_id": "call_mock_1", "content": "shipped on Monday"}
    messages = [
        ASK,
        {"role": "assistant", "content": [{"type": "text", "text": "Checking."}, USE]},
        {"role": "user", "content": [result]},
    ]
    response = post(client, auth_headers, messages=messages)
    assert response.status_code == 200
    reply = response.json()["content"][0]["text"]
    assert reply == "Mock reply to tool results: shipped on Monday"
    sent = provider.seen[0].messages
    assert sent[1] == Message(
        "assistant",
        "Checking.",
        tool_calls=(ToolCall("call_mock_1", "orders__lookup", {"order_id": "KO-1"}),),
    )
    assert sent[2] == Message(
        "user", "", tool_results=(ToolResult("call_mock_1", "shipped on Monday"),)
    )


def test_tool_result_blocks_with_text_and_error(
    make_client: MakeClient, auth_headers: dict[str, str]
) -> None:
    provider = RecordingProvider()
    client = make_client(ProviderRouter({"mock": provider}))
    result = {
        "type": "tool_result",
        "tool_use_id": "call_mock_1",
        "content": [{"type": "text", "text": "order not found"}],
        "is_error": True,
    }
    messages = [
        ASK,
        {"role": "assistant", "content": [USE]},
        {"role": "user", "content": [result, {"type": "text", "text": "Try KO-2?"}]},
    ]
    assert post(client, auth_headers, messages=messages).status_code == 200
    sent = provider.seen[0].messages[2]
    assert sent.tool_results == (ToolResult("call_mock_1", "order not found", is_error=True),)
    assert sent.content == "Try KO-2?"


def test_stream_text_then_tool_call(make_client: MakeClient, auth_headers: dict[str, str]) -> None:
    call = ToolCall("call_a", "orders__lookup", {"order_id": "KO-1"})
    script: list[StreamEvent] = [
        TextDelta("Let me check."),
        ToolCallEvent(call),
        StreamEnd("tool_use", Usage(5, 9)),
    ]
    client = make_client(ProviderRouter({"mock": ScriptedProvider(script)}))
    events = events_of(post(client, auth_headers, stream=True).text)
    kinds = [(e["type"], e.get("index")) for e in events]
    assert kinds == [
        ("message_start", None),
        ("content_block_start", 0),
        ("content_block_delta", 0),
        ("content_block_stop", 0),
        ("content_block_start", 1),
        ("content_block_delta", 1),
        ("content_block_stop", 1),
        ("message_delta", None),
        ("message_stop", None),
    ]
    assert events[4]["content_block"] == {**USE, "id": "call_a", "input": {}}
    assert events[5]["delta"] == {"type": "input_json_delta", "partial_json": '{"order_id":"KO-1"}'}
    assert events[7]["delta"]["stop_reason"] == "tool_use"


def test_stream_tool_only_starts_at_index_0(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    events = events_of(post(client, auth_headers, stream=True).text)
    starts = [e for e in events if e["type"] == "content_block_start"]
    assert [(s["index"], s["content_block"]["type"]) for s in starts] == [(0, "tool_use")]


@pytest.mark.parametrize(
    "messages",
    [
        [
            ASK,
            {"role": "assistant", "content": [USE]},
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "call_other", "content": "x"}],
            },
        ],
        [
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "call_mock_1", "content": "x"}],
            }
        ],
    ],
    ids=["unknown-id", "no-preceding-call"],
)
def test_tool_result_unknown_id_400(
    client: TestClient, auth_headers: dict[str, str], messages: list[dict[str, Any]]
) -> None:
    response = post(client, auth_headers, messages=messages)
    assert response.status_code == 400
    assert "tool_use_id" in response.json()["error"]["message"]


def test_server_tool_type_400(client: TestClient, auth_headers: dict[str, str]) -> None:
    web = {"type": "web_search_20250305", "name": "web_search"}
    response = post(client, auth_headers, tools=[web])
    assert response.status_code == 400
    assert "tools[0]" in response.json()["error"]["message"]


def test_tool_result_with_image_400(client: TestClient, auth_headers: dict[str, str]) -> None:
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": ""}}
    result = {"type": "tool_result", "tool_use_id": "call_mock_1", "content": [image]}
    messages = [ASK, {"role": "assistant", "content": [USE]}, {"role": "user", "content": [result]}]
    assert post(client, auth_headers, messages=messages).status_code == 400


def test_invalid_tool_definitions_400(client: TestClient, auth_headers: dict[str, str]) -> None:
    bad_name = {"name": "orders.lookup", "input_schema": SCHEMA}
    bad_schema = {"name": "lookup", "input_schema": {"type": "objekt"}}
    assert (
        "tools[0].name" in post(client, auth_headers, tools=[bad_name]).json()["error"]["message"]
    )
    response = post(client, auth_headers, tools=[bad_schema])
    assert response.json()["error"]["message"] == "tools[0].input_schema: not a valid JSON Schema."


def test_disable_parallel_tool_use_400(client: TestClient, auth_headers: dict[str, str]) -> None:
    response = post(
        client, auth_headers, tool_choice={"type": "auto", "disable_parallel_tool_use": True}
    )
    assert response.status_code == 400
    assert "disable_parallel_tool_use" in response.json()["error"]["message"]


def test_deeply_nested_tool_use_input_400(client: TestClient, auth_headers: dict[str, str]) -> None:
    value: Any = 1
    for _ in range(100):
        value = {"a": value}
    use = {**USE, "input": value}
    response = post(client, auth_headers, messages=[ASK, {"role": "assistant", "content": [use]}])
    assert response.status_code == 400
    assert "nested too deeply" in response.json()["error"]["message"]
