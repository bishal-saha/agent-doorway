"""Adapter for any OpenAI-compatible Chat Completions server (OpenAI, vLLM, Ollama, ...)."""

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx2

from agent_doorway.providers.base import (
    ChatRequest,
    ChatResponse,
    StopReason,
    StreamEnd,
    StreamEvent,
    TextDelta,
    Usage,
)
from agent_doorway.providers.http import PARSE_ERRORS, HttpProvider
from agent_doorway.providers.sse import iter_sse


def stop_reason(finish_reason: object) -> StopReason:
    return "max_tokens" if finish_reason == "length" else "end_turn"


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
        messages = [{"role": m.role, "content": m.content} for m in request.messages]
        if request.system is not None:
            messages.insert(0, {"role": "system", "content": request.system})
        payload: dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_tokens,
            "messages": messages,
        }
        if request.temperature is not None:
            payload["temperature"] = request.temperature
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
            return ChatResponse(
                model=data.get("model", request.model),
                text=choice["message"].get("content") or "",
                stop_reason=stop_reason(choice.get("finish_reason")),
                usage=usage(data["usage"]),
            )
        except PARSE_ERRORS:
            raise self._malformed() from None

    async def stream(self, request: ChatRequest) -> AsyncIterator[StreamEvent]:
        reason: StopReason = "end_turn"
        totals = Usage(input_tokens=0, output_tokens=0)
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
                        yield StreamEnd(reason, totals)
                        return
                    data = json.loads(raw)
                    if error := data.get("error"):
                        # An in-stream error (vLLM sends one, then [DONE]): never a short answer.
                        raise self._error(None, str(error.get("message")), retryable=True)
                    if data.get("usage"):
                        totals = usage(data["usage"])
                    for choice in data.get("choices", []):
                        if text := choice.get("delta", {}).get("content"):
                            yield TextDelta(text=text)
                        if choice.get("finish_reason"):
                            reason = stop_reason(choice["finish_reason"])
        except httpx2.HTTPError as exc:
            raise self._network_error(exc) from None
        except PARSE_ERRORS:
            raise self._malformed() from None
        raise self._error(None, "stream ended before [DONE]", retryable=True)
