"""The official MCP Python client works against /v1/mcp/{server} unchanged."""

from collections.abc import Callable

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from mcp_fixtures import UPSTREAM_URL, Counters, factory_for, serving

pytestmark = pytest.mark.anyio
POLICY = (
    'teams:\n  support:\n    tools: ["orders.lookup"]\n'
    f"mcp_servers:\n  orders:\n    url: {UPSTREAM_URL}\n"
)


async def test_mcp_client_lists_and_calls(
    make_client: Callable[..., TestClient], test_key: str
) -> None:
    async with serving(Counters()) as upstream:
        app = make_client(policies={"acme": POLICY}, upstreams=factory_for(upstream)).app
        assert isinstance(app, FastAPI)
        async with app.router.lifespan_context(app):
            http = httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                headers={"Authorization": f"Bearer {test_key}"},
            )
            transport = streamable_http_client("http://gateway/v1/mcp/orders", http_client=http)
            async with http, Client(transport) as client:
                tools = [tool.name for tool in (await client.list_tools()).tools]
                result = await client.call_tool("lookup", {"order_id": "KO-7"})
    assert tools == ["lookup"]
    assert not result.is_error
    assert "KO-7" in result.content[0].text  # type: ignore[union-attr]
