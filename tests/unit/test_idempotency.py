"""Write tools with an idempotency key run once, through the proxy (memory store)."""

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import anyio
import pytest
from mcp import Client
from redis.exceptions import ConnectionError as RedisConnectionError

from agent_doorway.auth.principal import Principal
from agent_doorway.mcp_proxy.context import ProxyContext, current_proxy
from agent_doorway.mcp_proxy.idempotency import FailOpenStore, IdempotencyStore, MemoryStore
from agent_doorway.mcp_proxy.server import build_server
from agent_doorway.policy.model import parse_policy
from mcp_fixtures import UPSTREAM_URL, Counters, factory_for, serving
from shared_idempotency import ALL

pytestmark = pytest.mark.anyio
PRINCIPAL = Principal(uuid.uuid4(), "acme", uuid.uuid4(), "support", uuid.uuid4(), "dw_00000000")
POLICY = parse_policy(
    'teams:\n  support:\n    tools: ["orders.*"]\n'
    f"mcp_servers:\n  orders:\n    url: {UPSTREAM_URL}\n    timeout_seconds: 5\n",
    "acme.yaml",
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def make_memory() -> IdempotencyStore:
    return MemoryStore()


@pytest.mark.parametrize("behaviour", ALL, ids=lambda f: f.__name__)
async def test_memory_store(behaviour: Callable[..., Awaitable[None]]) -> None:
    await behaviour(make_memory)


@asynccontextmanager
async def proxied(counters: Counters, store: IdempotencyStore) -> AsyncIterator[Client]:
    token = current_proxy.set(
        ProxyContext(PRINCIPAL, POLICY, "orders", POLICY.mcp_servers["orders"])
    )
    try:
        async with serving(counters) as http, Client(build_server(factory_for(http), store)) as c:
            yield c
    finally:
        current_proxy.reset(token)


def key(value: str) -> dict[str, Any]:
    return {"idempotency-key": value}


async def test_same_key_runs_once() -> None:
    counters = Counters()
    async with proxied(counters, MemoryStore()) as client:
        first = await client.call_tool("issue", {"amount": 5}, meta=key("refund-ko-1"))
        again = await client.call_tool("issue", {"amount": 5}, meta=key("refund-ko-1"))
        other = await client.call_tool("issue", {"amount": 5}, meta=key("refund-ko-2"))
        no_key = await client.call_tool("issue", {"amount": 5})
    assert counters.issued == 3  # first, other, no_key: the retry was answered from the store
    assert again.content == first.content
    assert not other.is_error and not no_key.is_error


async def test_concurrent_same_key_one_runs() -> None:
    counters = Counters()
    results: list[Any] = []
    async with proxied(counters, MemoryStore()) as client:

        async def call() -> None:
            args = {"amount": 5, "seconds": 0.3}
            results.append(await client.call_tool("slow_issue", args, meta=key("refund-ko-9")))

        async with anyio.create_task_group() as group:
            group.start_soon(call)
            await anyio.sleep(0.05)
            group.start_soon(call)
    assert counters.issued == 1
    refused = [r for r in results if r.is_error]
    assert len(refused) == 1
    assert refused[0].content[0].text == (
        "A call with this idempotency key is already in progress."
    )


async def test_read_only_tool_not_deduplicated() -> None:
    counters = Counters()
    async with proxied(counters, MemoryStore()) as client:
        for _ in range(2):
            await client.call_tool("lookup", {"order_id": "KO-1"}, meta=key("same"))
    assert counters.reads == 2


async def test_failure_does_not_store() -> None:
    counters = Counters()
    async with proxied(counters, MemoryStore()) as client:
        failed = await client.call_tool("issue", {"amount": -1}, meta=key("refund-ko-3"))
        retried = await client.call_tool("issue", {"amount": 5}, meta=key("refund-ko-3"))
    assert failed.is_error
    assert not retried.is_error and counters.issued == 1  # the retry really ran


async def test_key_forwarded_upstream() -> None:
    counters = Counters()
    async with proxied(counters, MemoryStore()) as client:
        await client.call_tool("issue", {"amount": 5}, meta=key("refund-ko-4"))
    assert counters.seen_meta[-1].get("idempotency-key") == "refund-ko-4"


@pytest.mark.parametrize("bad", ["", "x" * 129, "has space", "tab\there", "naïve"])
async def test_bad_key_format_is_tool_error(bad: str) -> None:
    counters = Counters()
    async with proxied(counters, MemoryStore()) as client:
        result = await client.call_tool("issue", {"amount": 5}, meta=key(bad))
    assert result.is_error
    assert result.content[0].text == ("Idempotency keys are 1-128 visible ASCII characters.")
    assert counters.issued == 0


class DownStore:
    async def begin(self, key: str) -> Any:
        raise RedisConnectionError("redis is down")

    async def finish(self, key: str, result: Any) -> None:
        raise RedisConnectionError("redis is down")

    async def abandon(self, key: str) -> None:
        raise RedisConnectionError("redis is down")


async def test_store_down_fails_open(caplog: pytest.LogCaptureFixture) -> None:
    counters = Counters()
    async with proxied(counters, FailOpenStore(DownStore())) as client:
        first = await client.call_tool("issue", {"amount": 5}, meta=key("refund-ko-5"))
        again = await client.call_tool("issue", {"amount": 5}, meta=key("refund-ko-5"))
    assert not first.is_error and not again.is_error
    assert counters.issued == 2  # no dedupe without a store, but no outage either
    assert "idempotency store unavailable" in caplog.text
