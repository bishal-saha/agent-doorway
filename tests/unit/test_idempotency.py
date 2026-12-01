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

    async def mark_unknown(self, key: str) -> None:
        raise RedisConnectionError("redis is down")


async def test_store_down_fails_open(caplog: pytest.LogCaptureFixture) -> None:
    counters = Counters()
    async with proxied(counters, FailOpenStore(DownStore())) as client:
        first = await client.call_tool("issue", {"amount": 5}, meta=key("refund-ko-5"))
        again = await client.call_tool("issue", {"amount": 5}, meta=key("refund-ko-5"))
    assert not first.is_error and not again.is_error
    assert counters.issued == 2  # no dedupe without a store, but no outage either
    assert "idempotency store unavailable" in caplog.text


async def test_timeout_marks_outcome_unknown_and_retry_is_refused() -> None:
    # The write may have happened: a retry must not run it again.
    policy = parse_policy(
        'teams:\n  support:\n    tools: ["orders.*"]\n'
        f"mcp_servers:\n  orders:\n    url: {UPSTREAM_URL}\n    timeout_seconds: 0.3\n",
        "acme.yaml",
    )
    counters = Counters()
    store = MemoryStore()
    token = current_proxy.set(
        ProxyContext(PRINCIPAL, policy, "orders", policy.mcp_servers["orders"])
    )
    try:
        async with serving(counters) as http, Client(build_server(factory_for(http), store)) as c:
            args = {"amount": 5, "seconds": 0.8}
            first = await c.call_tool("slow_issue", args, meta=key("refund-ko-6"))
            retry = await c.call_tool("slow_issue", args, meta=key("refund-ko-6"))
            await anyio.sleep(1.0)  # give any write still running upstream time to finish
    finally:
        current_proxy.reset(token)
    assert first.is_error and "did not answer" in first.content[0].text
    assert retry.is_error
    assert retry.content[0].text == (
        "The outcome of an earlier call with this idempotency key is unknown (it timed out or "
        "failed after it was sent). Check before retrying with a new key."
    )
    # Never twice. (In-process, the gateway's timeout also cancels the upstream's write, so it is
    # 0 here; a real remote server may finish it, making 1. The retry never adds another.)
    assert counters.issued <= 1


async def test_key_scoped_to_team_and_arguments() -> None:
    counters = Counters()
    store = MemoryStore()
    async with proxied(counters, store) as client:
        await client.call_tool("issue", {"amount": 5}, meta=key("order-123"))
        different_args = await client.call_tool("issue", {"amount": 7}, meta=key("order-123"))
    other_team = Principal(uuid.uuid4(), "acme", uuid.uuid4(), "finance", uuid.uuid4(), "dw_2")
    policy = parse_policy(
        'teams:\n  finance:\n    tools: ["orders.*"]\n'
        f"mcp_servers:\n  orders:\n    url: {UPSTREAM_URL}\n",
        "acme.yaml",
    )
    token = current_proxy.set(
        ProxyContext(other_team, policy, "orders", policy.mcp_servers["orders"])
    )
    try:
        async with serving(counters) as http, Client(build_server(factory_for(http), store)) as c:
            other = await c.call_tool("issue", {"amount": 5}, meta=key("order-123"))
    finally:
        current_proxy.reset(token)
    # Neither replays the first team's stored result: each really ran.
    assert counters.issued == 3
    assert '"amount":7.0' in different_args.content[0].text.replace(" ", "")
    assert not other.is_error


def test_store_key_has_no_separator_collisions() -> None:
    from agent_doorway.mcp_proxy.server import _store_key

    proxy = ProxyContext(PRINCIPAL, POLICY, "orders", POLICY.mcp_servers["orders"])
    assert _store_key(proxy, "a|b", "c", {}) != _store_key(proxy, "a", "b|c", {})
    assert _store_key(proxy, "t", "k", {"x": 1}) != _store_key(proxy, "t", "k", {"x": 2})
