"""A deterministic provider: no network, no key, no cost. For tests, CI, demos and load tests.

Fault injection is chosen by the model name, so a demo or test can make it fail on purpose:

- ``mock-error-<status>``: every call fails with that HTTP status (e.g. ``mock-error-503``);
- ``mock-slow-<ms>``: answers normally after a delay (e.g. ``mock-slow-2000``);
- ``mock-cut``: a stream sends its first word, then fails (a dropped connection).
"""

import asyncio
import re
from collections.abc import AsyncIterator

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
from agent_doorway.providers.http import RETRYABLE_STATUSES

FAULT = re.compile(r"mock-(error|slow)-(\d+)")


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
        last_user = next((m.content for m in reversed(request.messages) if m.role == "user"), "")
        words = f"Mock reply to: {last_user}".split()
        stop: StopReason = "end_turn"
        if len(words) > request.max_tokens:
            words, stop = words[: request.max_tokens], "max_tokens"
        # "Tokens" are whitespace-separated words: crude, but stable and easy to check by hand.
        prompt = [request.system or "", *(m.content for m in request.messages)]
        input_tokens = sum(len(text.split()) for text in prompt)
        return words, stop, Usage(input_tokens=input_tokens, output_tokens=len(words))

    async def complete(self, request: ChatRequest) -> ChatResponse:
        await self._inject(request.model)
        words, stop, usage = self._reply(request)
        return ChatResponse(
            model=request.model, text=" ".join(words), stop_reason=stop, usage=usage
        )

    async def stream(self, request: ChatRequest) -> AsyncIterator[StreamEvent]:
        await self._inject(request.model)
        words, stop, usage = self._reply(request)
        for i, word in enumerate(words):
            yield TextDelta(text=word if i == 0 else f" {word}")
            if request.model == "mock-cut":
                raise ProviderError(self.name, None, "injected stream cut", retryable=True)
        yield StreamEnd(stop_reason=stop, usage=usage)
