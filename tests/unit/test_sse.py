from collections.abc import AsyncIterator

import pytest

from agent_doorway.providers.sse import iter_sse

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def lines(text: str) -> AsyncIterator[str]:
    for line in text.split("\n"):
        yield line


async def parse(text: str) -> list[tuple[str | None, str]]:
    return [record async for record in iter_sse(lines(text))]


async def test_parses_events_and_data() -> None:
    text = 'event: ping\ndata: {"type":"ping"}\n\ndata: {"a":1}\n\n'
    assert await parse(text) == [("ping", '{"type":"ping"}'), (None, '{"a":1}')]


async def test_multiline_data_joined() -> None:
    assert await parse("data: one\ndata: two\n\n") == [(None, "one\ntwo")]


async def test_ignores_comments_ids_and_retry() -> None:
    assert await parse(": keep-alive\nid: 7\nretry: 1000\ndata: x\n\n") == [(None, "x")]


async def test_last_record_without_blank_line() -> None:
    # A stream that ends without the final blank line still delivers its last record.
    assert await parse("data: last") == [(None, "last")]


async def test_data_without_space() -> None:
    assert await parse("data:x\n\n") == [(None, "x")]
