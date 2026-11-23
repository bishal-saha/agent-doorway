"""A minimal server-sent events parser for reading upstream streams."""

from collections.abc import AsyncIterator


async def iter_sse(lines: AsyncIterator[str]) -> AsyncIterator[tuple[str | None, str]]:
    """Yield ``(event, data)`` for each record. Records end at a blank line.

    Follows the parts of the SSE spec that LLM APIs use: ``event:`` names the record, ``data:``
    lines are joined with newlines, ``:`` lines are comments; ``id:`` and ``retry:`` are ignored.
    """
    event: str | None = None
    data: list[str] = []
    async for raw in lines:
        line = raw.rstrip("\r")
        if not line:
            if data:
                yield event, "\n".join(data)
            event, data = None, []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if field == "event":
            event = value
        elif field == "data":
            data.append(value)
    if data:  # the stream ended without a final blank line
        yield event, "\n".join(data)
