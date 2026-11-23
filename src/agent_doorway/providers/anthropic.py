"""Anthropic Messages API adapter (https://docs.anthropic.com/en/api/messages)."""

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx2

from agent_doorway.providers.base import (
    ChatRequest,
    ChatResponse,
    ProviderError,
    StopReason,
    StreamEnd,
    StreamEvent,
    TextDelta,
    Usage,
)
from agent_doorway.providers.sse import iter_sse

ANTHROPIC_VERSION = "2023-06-01"
# Statuses where trying again later can succeed (529 is Anthropic's "overloaded").
RETRYABLE_STATUSES = frozenset({408, 409, 429, 500, 502, 503, 504, 529})
# What a response that isn't the JSON we expect raises while we read it.
PARSE_ERRORS = (ValueError, KeyError, TypeError, IndexError, AttributeError)
# In-stream error types mapped to the HTTP status they would have had.
STREAM_ERROR_STATUS = {"overloaded_error": 529, "rate_limit_error": 429, "api_error": 500}


def stop_reason(value: object) -> StopReason:
    if value == "max_tokens" or value == "stop_sequence":
        return value
    return "end_turn"  # end_turn, and anything newer this phase doesn't model yet


def error_message(body: bytes, status: int) -> str:
    try:
        message = json.loads(body)["error"]["message"]
    except (ValueError, KeyError, TypeError):
        return f"HTTP {status}"
    return str(message)


class AnthropicProvider:
    name = "anthropic"

    def __init__(
        self, api_key: str, base_url: str, client: httpx2.AsyncClient, timeout_seconds: float
    ) -> None:
        self._api_key = api_key
        self._url = base_url.rstrip("/") + "/v1/messages"
        self._client = client
        self._timeout = timeout_seconds

    def _headers(self) -> dict[str, str]:
        return {"x-api-key": self._api_key, "anthropic-version": ANTHROPIC_VERSION}

    def _payload(self, request: ChatRequest, stream: bool) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_tokens,
            "messages": [{"role": m.role, "content": m.content} for m in request.messages],
        }
        if request.system is not None:
            payload["system"] = request.system
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        if stream:
            payload["stream"] = True
        return payload

    def _error(self, status: int | None, message: str, retryable: bool) -> ProviderError:
        # Belt and braces: never let the key reach an exception, a log line or a client.
        return ProviderError(
            self.name, status, message.replace(self._api_key, "[redacted]"), retryable
        )

    def _http_error(self, status: int, body: bytes) -> ProviderError:
        return self._error(status, error_message(body, status), status in RETRYABLE_STATUSES)

    def _network_error(self, exc: httpx2.HTTPError) -> ProviderError:
        # Only the exception type: its text can include the URL and other details.
        return self._error(None, type(exc).__name__, retryable=True)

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
            usage = Usage(data["usage"]["input_tokens"], data["usage"]["output_tokens"])
            return ChatResponse(
                model=data.get("model", request.model),
                text=text,
                stop_reason=stop_reason(data.get("stop_reason")),
                usage=usage,
            )
        except PARSE_ERRORS:
            # Not JSON, or JSON of the wrong shape (e.g. a wrong base URL serving HTML).
            raise self._error(None, "malformed upstream response", retryable=False) from None

    async def stream(self, request: ChatRequest) -> AsyncIterator[StreamEvent]:
        input_tokens = output_tokens = 0
        reason: StopReason = "end_turn"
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
                    elif event == "content_block_delta" and data["delta"]["type"] == "text_delta":
                        yield TextDelta(text=data["delta"]["text"])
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
            # Not JSON, or JSON of the wrong shape (e.g. a wrong base URL serving HTML).
            raise self._error(None, "malformed upstream response", retryable=False) from None
        raise self._error(None, "stream ended before message_stop", retryable=True)
