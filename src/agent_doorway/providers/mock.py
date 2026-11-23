"""A deterministic provider: no network, no key, no cost. For tests, CI, demos and load tests."""

from collections.abc import AsyncIterator

from agent_doorway.providers.base import (
    ChatRequest,
    ChatResponse,
    StopReason,
    StreamEnd,
    StreamEvent,
    TextDelta,
    Usage,
)


class MockProvider:
    name = "mock"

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
        words, stop, usage = self._reply(request)
        return ChatResponse(
            model=request.model, text=" ".join(words), stop_reason=stop, usage=usage
        )

    async def stream(self, request: ChatRequest) -> AsyncIterator[StreamEvent]:
        words, stop, usage = self._reply(request)
        for i, word in enumerate(words):
            yield TextDelta(text=word if i == 0 else f" {word}")
        yield StreamEnd(stop_reason=stop, usage=usage)
