"""Adapter for any OpenAI-compatible Chat Completions server (OpenAI, vLLM, Ollama, ...)."""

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
    TextDelta,
    ToolCall,
    ToolCallEvent,
    ToolChoice,
    Usage,
)
from agent_doorway.providers.http import PARSE_ERRORS, HttpProvider
from agent_doorway.providers.sse import iter_sse


def stop_reason(finish_reason: object) -> StopReason:
    if finish_reason == "length":
        return "max_tokens"
    return "tool_use" if finish_reason == "tool_calls" else "end_turn"


def _arguments_json(arguments: dict[str, Any]) -> str:
    return json.dumps(arguments, separators=(",", ":"), ensure_ascii=False)


def _messages(message: Message) -> list[dict[str, Any]]:
    """One canonical turn as OpenAI messages: tool results become "tool" messages (the format has
    no error flag for them, so is_error is not carried), any text follows as a user message."""
    if message.role == "assistant":
        out: dict[str, Any] = {"role": "assistant", "content": message.content}
        if message.tool_calls:
            out["content"] = message.content or None
            out["tool_calls"] = [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {"name": c.name, "arguments": _arguments_json(c.arguments)},
                }
                for c in message.tool_calls
            ]
        return [out]
    results = [
        {"role": "tool", "tool_call_id": r.call_id, "content": r.content}
        for r in message.tool_results
    ]
    if message.content or not results:
        results.append({"role": "user", "content": message.content})
    return results


def _tool_choice(choice: ToolChoice) -> str | dict[str, Any]:
    if choice.mode == "tool":
        return {"type": "function", "function": {"name": choice.name}}
    return "required" if choice.mode == "any" else choice.mode


def usage(data: dict[str, Any]) -> Usage:
    return Usage(input_tokens=data["prompt_tokens"], output_tokens=data["completion_tokens"])


class OpenAICompatProvider(HttpProvider):
    name = "openai"

    def __init__(
        self,
        base_url: str,
        api_key: str | None,
        client: httpx2.AsyncClient,
        timeout_seconds: float,
    ) -> None:
        super().__init__(api_key, client, timeout_seconds)
        self._url = base_url.rstrip("/") + "/chat/completions"  # base_url includes /v1

    def _headers(self) -> dict[str, str]:
        # Local servers usually need no key; send the header only when there is one.
        return {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}

    def _payload(self, request: ChatRequest, stream: bool) -> dict[str, Any]:
        messages = [out for m in request.messages for out in _messages(m)]
        if request.system is not None:
            messages.insert(0, {"role": "system", "content": request.system})
        payload: dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_tokens,
            "messages": messages,
        }
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        if request.tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {"name": t.name, "parameters": t.input_schema}
                    | ({"description": t.description} if t.description is not None else {}),
                }
                for t in request.tools
            ]
        if request.tool_choice is not None:
            payload["tool_choice"] = _tool_choice(request.tool_choice)
        if stream:
            # Without include_usage the stream carries no token counts at all.
            payload["stream"] = True
            payload["stream_options"] = {"include_usage": True}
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
            choice = data["choices"][0]
            calls = tuple(
                ToolCall(
                    c["id"], c["function"]["name"], self._arguments(c["function"]["arguments"])
                )
                for c in choice["message"].get("tool_calls") or ()
            )
            reason = stop_reason(choice.get("finish_reason"))
            return ChatResponse(
                model=data.get("model", request.model),
                text=choice["message"].get("content") or "",
                # Some servers (vLLM, Ollama parsers) end a tool call with "stop"; a turn that
                # calls tools is a tool_use turn, or agent loops keyed on it would stall.
                stop_reason="tool_use" if calls and reason == "end_turn" else reason,
                usage=usage(data["usage"]),
                tool_calls=calls,
            )
        except PARSE_ERRORS:
            raise self._malformed() from None

    def _arguments(self, raw: str) -> dict[str, Any]:
        try:
            value = json.loads(raw) if raw else {}
        except ValueError:
            value = None
        if not isinstance(value, dict):
            # The upstream finished the call, so retrying would only repeat the same answer.
            raise self._error(None, "malformed tool arguments from the upstream", retryable=False)
        return value

    def _flush(self, open_calls: dict[int, list[str]]) -> list[ToolCallEvent]:
        """Every buffered call, whole, in index order; the buffer is emptied."""
        events = []
        for index in sorted(open_calls):
            call_id, name, *parts = open_calls[index]
            events.append(ToolCallEvent(ToolCall(call_id, name, self._arguments("".join(parts)))))
        open_calls.clear()
        return events

    async def stream(self, request: ChatRequest) -> AsyncIterator[StreamEvent]:
        reason: StopReason = "end_turn"
        totals = Usage(input_tokens=0, output_tokens=0)
        # Tool calls arrive as fragments keyed by "index": the first carries id and name, later
        # ones carry pieces of the arguments. Each call is held until the choice finishes.
        open_calls: dict[int, list[str]] = {}  # index -> [id, name, argument parts...]
        called = False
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
                async for _, raw in iter_sse(response.aiter_lines()):
                    if raw == "[DONE]":
                        for event in self._flush(open_calls):
                            called = True
                            yield event
                        if called and reason == "end_turn":
                            reason = "tool_use"  # see complete(): some servers say "stop"
                        yield StreamEnd(reason, totals)
                        return
                    data = json.loads(raw)
                    if error := data.get("error"):
                        # An in-stream error (vLLM sends one, then [DONE]): never a short answer.
                        raise self._error(None, str(error.get("message")), retryable=True)
                    if data.get("usage"):
                        totals = usage(data["usage"])
                    for choice in data.get("choices", []):
                        delta = choice.get("delta", {})
                        if text := delta.get("content"):
                            yield TextDelta(text=text)
                        for fragment in delta.get("tool_calls") or ():
                            parts = open_calls.setdefault(fragment["index"], ["", ""])
                            parts[0] = fragment.get("id") or parts[0]
                            function = fragment.get("function", {})
                            parts[1] = function.get("name") or parts[1]
                            parts.append(function.get("arguments") or "")
                        if choice.get("finish_reason"):
                            reason = stop_reason(choice["finish_reason"])
                            for event in self._flush(open_calls):
                                called = True
                                yield event
        except httpx2.HTTPError as exc:
            raise self._network_error(exc) from None
        except PARSE_ERRORS:
            raise self._malformed() from None
        raise self._error(None, "stream ended before [DONE]", retryable=True)
