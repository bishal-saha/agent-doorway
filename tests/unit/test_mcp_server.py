"""The proxy MCP server: lists only allowed tools and refuses everything else before forwarding."""

import logging
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx2
import pytest
from mcp import Client

from agent_doorway.auth.principal import Principal
from agent_doorway.mcp_proxy.context import ProxyContext, current_proxy
from agent_doorway.mcp_proxy.server import build_server
from agent_doorway.policy.model import McpServer, Policy, parse_policy
from mcp_fixtures import UPSTREAM_URL, Counters, UpstreamFactory, factory_for, serving

pytestmark = pytest.mark.anyio
PRINCIPAL = Principal(uuid.uuid4(), "acme", uuid.uuid4(), "support", uuid.uuid4(), "dw_00000000")
POLICY = parse_policy(
    'teams:\n  support:\n    tools: ["orders.lookup", "orders.issue", "orders.sleep"]\n'
    f"mcp_servers:\n  orders:\n    url: {UPSTREAM_URL}\n    timeout_seconds: 0.5\n",
    "acme.yaml",
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@asynccontextmanager
async def proxy(
    factory: UpstreamFactory, policy: Policy = POLICY, server: str = "orders"
) -> AsyncIterator[Client]:
    token = current_proxy.set(ProxyContext(PRINCIPAL, policy, server, policy.mcp_servers[server]))
    try:
        async with Client(build_server(factory)) as client:
            yield client
    finally:
        current_proxy.reset(token)


def text(result: Any) -> str:
    return str(result.content[0].text)


async def test_list_filters_to_team_tools() -> None:
    async with serving(Counters()) as http, proxy(factory_for(http)) as client:
        names = {tool.name for tool in (await client.list_tools()).tools}
    assert names == {"lookup", "issue", "sleep"}  # admin_reset is hidden


async def test_list_for_team_without_tools_is_empty() -> None:
    policy = parse_policy(f"mcp_servers:\n  orders:\n    url: {UPSTREAM_URL}\n", "acme.yaml")
    async with serving(Counters()) as http, proxy(factory_for(http), policy) as client:
        assert (await client.list_tools()).tools == []


async def test_hidden_tool_called_by_name_refused_not_forwarded(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="agent_doorway")
    counters = Counters()
    async with serving(counters) as http, proxy(factory_for(http)) as client:
        result = await client.call_tool("admin_reset", {"why": "secret-argument"})
    assert result.is_error
    assert text(result) == "Tool 'orders.admin_reset' is not allowed for team acme/support."
    assert counters.issued == 0  # never reached the upstream
    assert "rule=teams.support.tools" in caplog.text
    assert "secret-argument" not in caplog.text


async def test_unknown_tool_refused() -> None:
    policy = parse_policy(
        'teams:\n  support:\n    tools: ["orders.*"]\n'
        f"mcp_servers:\n  orders:\n    url: {UPSTREAM_URL}\n",
        "acme.yaml",
    )
    async with serving(Counters()) as http, proxy(factory_for(http), policy) as client:
        result = await client.call_tool("drop_tables", {})
    assert result.is_error
    assert text(result) == "Tool 'orders.drop_tables' does not exist on server 'orders'."


async def test_invalid_arguments_refused_not_forwarded() -> None:
    counters = Counters()
    async with serving(counters) as http, proxy(factory_for(http)) as client:
        bad_pattern = await client.call_tool("lookup", {"order_id": "jane@example.com"})
        bad_type = await client.call_tool("issue", {"amount": "lots"})
    assert bad_pattern.is_error and bad_type.is_error
    assert text(bad_type) == (
        "Invalid arguments for tool 'orders.issue': schema properties/amount fails 'type'."
    )
    assert "jane@example.com" not in text(bad_pattern)
    assert counters.issued == 0


async def test_allowed_call_forwarded_result_passed_through() -> None:
    counters = Counters()
    async with serving(counters) as http, proxy(factory_for(http)) as client:
        found = await client.call_tool("lookup", {"order_id": "KO-1"})
        missing = await client.call_tool("lookup", {"order_id": "KO-404"})
        issued = await client.call_tool("issue", {"amount": 5})
    assert not found.is_error
    assert '"status":"shipped"' in text(found).replace(" ", "")
    assert missing.is_error and "No order KO-404." in text(missing)  # the tool's own answer
    assert not issued.is_error and counters.issued == 1


async def test_timeout_is_tool_error_within_budget() -> None:
    async with serving(Counters()) as http, proxy(factory_for(http)) as client:
        started = time.perf_counter()
        result = await client.call_tool("sleep", {"seconds": 5})
        elapsed = time.perf_counter() - started
    assert result.is_error
    assert text(result) == "Server 'orders' did not answer within 0.5 s."
    assert elapsed < 2.0


async def test_upstream_failure_text_not_forwarded(caplog: pytest.LogCaptureFixture) -> None:
    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("internal detail: 10.0.0.5 refused")

    broken = httpx2.AsyncClient(transport=httpx2.MockTransport(refuse))
    async with proxy(factory_for(broken)) as client:
        result = await client.call_tool("lookup", {"order_id": "KO-1"})
        listed = await client.list_tools()
    assert result.is_error
    assert text(result) == "Server 'orders' failed."
    assert "10.0.0.5" not in text(result)
    assert listed.tools == []  # a server that can't be reached offers no tools
    await broken.aclose()


async def test_server_config_comes_from_context_not_arguments() -> None:
    # Two policies pointing the same name at different servers: each call uses its own context.
    other = parse_policy(
        'teams:\n  support:\n    tools: ["orders.lookup"]\n'
        "mcp_servers:\n  orders:\n    url: http://elsewhere.test/mcp\n",
        "acme.yaml",
    )
    seen: list[str] = []

    def record(server: McpServer) -> Any:
        seen.append(server.url)
        raise RuntimeError("not connecting in this test")

    async with proxy(record, other) as client:
        await client.call_tool("lookup", {"order_id": "KO-1"})
    assert seen == ["http://elsewhere.test/mcp"]
