"""A deterministic provider: no network, no key, no cost. For tests, CI, demos and load tests.

Fault injection is chosen by the model name, so a demo or test can make it fail on purpose:

- ``mock-error-<status>``: every call fails with that HTTP status (e.g. ``mock-error-503``);
- ``mock-slow-<ms>``: answers normally after a delay (e.g. ``mock-slow-2000``);
- ``mock-cut``: a stream sends its first word, then fails (a dropped connection).

Tool calls (phase 5), also deterministic:

- if the request declares tools and the last user message contains ``/tool <name> <json-object>``
  for one of them, the mock calls that tool (id ``call_mock_1``) instead of answering;
- if the last message carries tool results, the reply is
  ``Mock reply to tool results: <each result's content, joined by " | ">``.
"""

import asyncio
import json
import re
from collections.abc import AsyncIterator

from agent_doorway.providers.base import (
    ChatRequest,
    ChatResponse,
    ProviderError,
    StopReason,
    StreamEnd,
    StreamEvent,
    StreamStart,
    TextDelta,
    ToolCall,
    ToolCallEvent,
    Usage,
)
from agent_doorway.providers.http import RETRYABLE_STATUSES

FAULT = re.compile(r"mock-(error|slow)-(\d+)")
TOOL_MARKER = re.compile(r"/tool ([A-Za-z0-9_-]{1,64}) (\{.*\})", re.DOTALL)


def _tool_call(request: ChatRequest) -> ToolCall | None:
    """The tool call the last user message asks for: a declared tool name and a JSON object."""
    if not request.tools or not request.messages or request.messages[-1].role != "user":
        return None
    match = TOOL_MARKER.search(request.messages[-1].content)
    if match is None or match.group(1) not in {tool.name for tool in request.tools}:
        return None
    try:
        arguments = json.loads(match.group(2))
    except ValueError:
        return None
    if not isinstance(arguments, dict):
        return None
    return ToolCall(id="call_mock_1", name=match.group(1), arguments=arguments)


class MockProvider:
    name = "mock"
    calls = 0  # how many requests reached this provider (tests count retries with it)

    async def _inject(self, model: str) -> None:
        """Count the call, then fail or wait if the model name asks for it."""
        self.calls += 1
        if match := FAULT.fullmatch(model):
            kind, number = match.group(1), int(match.group(2))
            if kind == "error":
                retryable = number in RETRYABLE_STATUSES
                raise ProviderError(self.name, number, "injected failure", retryable)
            await asyncio.sleep(number / 1000)

    def _reply(self, request: ChatRequest) -> tuple[list[str], StopReason, Usage]:
        last = request.messages[-1] if request.messages else None
        if last is not None and last.tool_results:
            text = " | ".join(result.content for result in last.tool_results)
            words = f"Mock reply to tool results: {text}".split()
        else:
            last_user = next(
                (m.content for m in reversed(request.messages) if m.role == "user"), ""
            )
            words = f"Mock reply to: {last_user}".split()
        stop: StopReason = "end_turn"
        if len(words) > request.max_tokens:
            words, stop = words[: request.max_tokens], "max_tokens"
        # "Tokens" are whitespace-separated words: crude, but stable and easy to check by hand.
        return words, stop, Usage(input_tokens=_input_tokens(request), output_tokens=len(words))

    async def complete(self, request: ChatRequest) -> ChatResponse:
        await self._inject(request.model)
        if (call := _tool_call(request)) is not None:
            usage = Usage(_input_tokens(request), _call_tokens(call))
            return ChatResponse(request.model, "", "tool_use", usage, tool_calls=(call,))
        words, stop, usage = self._reply(request)
        return ChatResponse(
            model=request.model, text=" ".join(words), stop_reason=stop, usage=usage
        )

    async def stream(self, request: ChatRequest) -> AsyncIterator[StreamEvent]:
        await self._inject(request.model)
        if (call := _tool_call(request)) is not None:
            yield StreamStart(_input_tokens(request))
            yield ToolCallEvent(call)
            yield StreamEnd("tool_use", Usage(_input_tokens(request), _call_tokens(call)))
            return
        words, stop, usage = self._reply(request)
        yield StreamStart(usage.input_tokens)  # like Anthropic: the input count comes first
        for i, word in enumerate(words):
            yield TextDelta(text=word if i == 0 else f" {word}")
            if request.model == "mock-cut":
                raise ProviderError(self.name, None, "injected stream cut", retryable=True)
        yield StreamEnd(stop_reason=stop, usage=usage)


def _input_tokens(request: ChatRequest) -> int:
    # "Tokens" are whitespace-separated words: crude, but stable and easy to check by hand.
    texts = [request.system or ""]
    for message in request.messages:
        texts.append(message.content)
        texts.extend(result.content for result in message.tool_results)
        texts.extend(json.dumps(call.arguments) for call in message.tool_calls)
    return sum(len(text.split()) for text in texts)


def _call_tokens(call: ToolCall) -> int:
    return len(f"{call.name} {json.dumps(call.arguments)}".split())
