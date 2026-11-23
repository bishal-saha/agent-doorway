"""Server-sent events helpers shared by both streaming endpoints."""

import json
from collections.abc import AsyncGenerator, AsyncIterator, Mapping
from typing import Any

from agent_doorway.providers.base import ProviderError, StreamEvent


def sse(data: Mapping[str, Any], event: str | None = None) -> str:
    """One SSE record: optional ``event:`` line, one ``data:`` line, blank line."""
    head = f"event: {event}\n" if event else ""
    return f"{head}data: {json.dumps(data, separators=(',', ':'))}\n\n"


async def prime(events: AsyncIterator[StreamEvent]) -> AsyncGenerator[StreamEvent]:
    """Wait for the first event before the HTTP response starts.

    Once a 200 and the first bytes are sent, the status can't change. Awaiting the first event
    here means an upstream that fails straight away becomes a normal HTTP error (502, 429, ...)
    instead of a 200 with an error hidden in the stream.
    """
    try:
        first = await anext(events)
    except StopAsyncIteration:
        raise ProviderError("gateway", None, "provider sent an empty stream", False) from None

    async def replay() -> AsyncGenerator[StreamEvent]:
        try:
            yield first
            async for event in events:
                yield event
        finally:
            # Runs on normal end and when the client disconnects: closes the upstream stream too.
            close = getattr(events, "aclose", None)
            if close is not None:
                await close()

    return replay()
