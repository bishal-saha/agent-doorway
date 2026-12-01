"""Anthropic Messages API adapter (https://docs.anthropic.com/en/api/messages)."""

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx2

from agent_doorway.providers.base import (
    ChatRequest,
    ChatResponse,
    Message,
    StopReason,
    StreamEnd,
    StreamEvent,
    StreamStart,
    TextDelta,
    ToolCall,
    ToolCallEvent,
    Usage,
)
from agent_doorway.providers.http import PARSE_ERRORS, HttpProvider
from agent_doorway.providers.sse import iter_sse

ANTHROPIC_VERSION = "2023-06-01"
# In-stream error types mapped to the HTTP status they would have had.
STREAM_ERROR_STATUS = {"overloaded_error": 529, "rate_limit_error": 429, "api_error": 500}


def stop_reason(value: object) -> StopReason:
    if value == "max_tokens" or value == "stop_sequence" or value == "tool_use":
        return value
    return "end_turn"  # end_turn, and anything newer the gateway doesn't model yet


def _content(message: Message) -> str | list[dict[str, Any]]:
    """Plain text stays a string; a turn with tool calls or results becomes content blocks."""
    if not message.tool_calls and not message.tool_results:
        return message.content
    blocks: list[dict[str, Any]] = [
        {
            "type": "tool_result",
            "tool_use_id": r.call_id,
            "content": r.content,
            "is_error": r.is_error,
        }
        for r in message.tool_results
    ]  # results first: the Anthropic API wants them at the start of the user turn
    if message.content:
        blocks.append({"type": "text", "text": message.content})
    blocks += [
        {"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments}
        for c in message.tool_calls
    ]
    return blocks


class AnthropicProvider(HttpProvider):
    name = "anthropic"

    def __init__(
        self, api_key: str, base_url: str, client: httpx2.AsyncClient, timeout_seconds: float
    ) -> None:
        super().__init__(api_key, client, timeout_seconds)
        self._key = api_key
        self._url = base_url.rstrip("/") + "/v1/messages"

    def _headers(self) -> dict[str, str]:
        return {"x-api-key": self._key, "anthropic-version": ANTHROPIC_VERSION}

    def _payload(self, request: ChatRequest, stream: bool) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_tokens,
            "messages": [{"role": m.role, "content": _content(m)} for m in request.messages],
        }
        if request.tools:
            payload["tools"] = [
                {"name": t.name, "input_schema": t.input_schema}
                | ({"description": t.description} if t.description is not None else {})
                for t in request.tools
            ]
        if request.tool_choice is not None:
            choice: dict[str, Any] = {"type": request.tool_choice.mode}
            if request.tool_choice.name is not None:
                choice["name"] = request.tool_choice.name
            payload["tool_choice"] = choice
        if request.system is not None:
            payload["system"] = request.system
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        if stream:
            payload["stream"] = True
        return payload

    async def complete(self, request: ChatRequest) -> ChatResponse:
        try:
            response = await self._client.post(
                self._url,
                json=self._payload(request, stream=False),
                headers=self._headers(),
                timeout=self._timeout,
            )
        except httpx2.HTTPError as exc:
            raise self._network_error(exc) from None
        if response.status_code >= 400:
            raise self._http_error(response.status_code, response.content)
        try:
            data = response.json()
            text = "".join(b["text"] for b in data["content"] if b["type"] == "text")
            calls = tuple(
                ToolCall(b["id"], b["name"], dict(b["input"]))
                for b in data["content"]
                if b["type"] == "tool_use"
            )
            usage = Usage(data["usage"]["input_tokens"], data["usage"]["output_tokens"])
            return ChatResponse(
                model=data.get("model", request.model),
                text=text,
                stop_reason=stop_reason(data.get("stop_reason")),
                usage=usage,
                tool_calls=calls,
            )
        except PARSE_ERRORS:
            raise self._malformed() from None

    def _tool_input(self, parts: list[str]) -> dict[str, Any]:
        raw = "".join(parts)
        try:
            value = json.loads(raw) if raw else {}
        except ValueError:
            value = None
        if not isinstance(value, dict):
            # The upstream finished the block, so retrying would only repeat the same answer.
            raise self._error(None, "malformed tool input in the stream", retryable=False)
        return value

    async def stream(self, request: ChatRequest) -> AsyncIterator[StreamEvent]:
        input_tokens = output_tokens = 0
        started = False  # StreamStart sent (just before the first content)
        reason: StopReason = "end_turn"
        # Tool calls arrive as a tool_use block start, then input JSON in fragments, then a stop.
        # Each one is held until it is complete, so the gateway never passes on a partial call.
        open_calls: dict[int, tuple[str, str, list[str]]] = {}  # block index -> id, name, parts
        try:
            async with self._client.stream(
                "POST",
                self._url,
                json=self._payload(request, stream=True),
                headers=self._headers(),
                timeout=self._timeout,
            ) as response:
                if response.status_code >= 400:
                    raise self._http_error(response.status_code, await response.aread())
                async for event, raw in iter_sse(response.aiter_lines()):
                    data = json.loads(raw)
                    if event == "message_start":
                        usage = data["message"]["usage"]
                        input_tokens = usage.get("input_tokens", 0)
                        output_tokens = usage.get("output_tokens", 0)
                    elif event == "content_block_start":
                        block = data["content_block"]
                        if block["type"] == "tool_use":
                            open_calls[data["index"]] = (block["id"], block["name"], [])
                    elif event == "content_block_delta" and data["delta"]["type"] == "text_delta":
                        if not started:
                            started = True
                            yield StreamStart(input_tokens)
                        yield TextDelta(text=data["delta"]["text"])
                    elif (
                        event == "content_block_delta"
                        and data["delta"]["type"] == "input_json_delta"
                    ):
                        open_calls[data["index"]][2].append(data["delta"]["partial_json"])
                    elif event == "content_block_stop" and data["index"] in open_calls:
                        call_id, name, parts = open_calls.pop(data["index"])
                        call = ToolCall(call_id, name, self._tool_input(parts))
                        if not started:
                            started = True
                            yield StreamStart(input_tokens)
                        yield ToolCallEvent(call)
                    elif event == "message_delta":
                        reason = stop_reason(data["delta"].get("stop_reason"))
                        # Usage in message_delta is cumulative, so it replaces what we had.
                        output_tokens = data["usage"].get("output_tokens", output_tokens)
                        input_tokens = data["usage"].get("input_tokens") or input_tokens
                    elif event == "message_stop":
                        yield StreamEnd(reason, Usage(input_tokens, output_tokens))
                        return
                    elif event == "error":
                        error = data["error"]
                        status = STREAM_ERROR_STATUS.get(error.get("type", ""))
                        raise self._error(status, str(error.get("message")), status is not None)
        except httpx2.HTTPError as exc:
            raise self._network_error(exc) from None
        except PARSE_ERRORS:
            raise self._malformed() from None
        raise self._error(None, "stream ended before message_stop", retryable=True)
