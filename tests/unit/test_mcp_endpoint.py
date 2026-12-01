"""/v1/mcp/{server} through the real app: auth, rate limits, tenant isolation, egress, timeouts."""

import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import anyio
import anyio.lowlevel
import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from agent_doorway.auth.principal import Principal
from mcp_fixtures import UPSTREAM_URL, Counters, factory_for, serving

pytestmark = pytest.mark.anyio
ACME_KEY = "dw_00000000_" + "a" * 43
GLOBEX_KEY = "dw_11111111_" + "g" * 43
ACME = Principal(uuid.uuid4(), "acme", uuid.uuid4(), "support", uuid.uuid4(), "dw_00000000")
GLOBEX = Principal(uuid.uuid4(), "globex", uuid.uuid4(), "ops", uuid.uuid4(), "dw_11111111")
KEYS = {ACME_KEY: ACME, GLOBEX_KEY: GLOBEX}
POLICIES = {
    "acme": 'teams:\n  support:\n    tools: ["orders.lookup", "orders.sleep"]\n'
    f"mcp_servers:\n  orders:\n    url: {UPSTREAM_URL}\n    timeout_seconds: 1\n",
    "globex": 'teams:\n  ops:\n    tools: ["inventory.issue"]\n'
    f"mcp_servers:\n  inventory:\n    url: {UPSTREAM_URL}\n",
}
MakeClient = Callable[..., TestClient]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@asynccontextmanager
async def gateway(app: FastAPI) -> AsyncIterator[httpx2.AsyncClient]:
    """The app with its lifespan running, reached in this event loop (as the upstream is)."""
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://gateway") as client:
            yield client


@asynccontextmanager
async def mcp_client(http: httpx2.AsyncClient, server: str, key: str) -> AsyncIterator[Client]:
    authed = httpx2.AsyncClient(
        transport=http._transport,  # the same in-process app
        headers={"Authorization": f"Bearer {key}"},
    )
    url = f"http://gateway/v1/mcp/{server}"
    async with authed, Client(streamable_http_client(url, http_client=authed)) as client:
        yield client


def app_with(make_client: MakeClient, http: httpx2.AsyncClient | None, **kwargs: Any) -> FastAPI:
    upstreams = factory_for(http) if http is not None else None
    app = make_client(keys=KEYS, policies=POLICIES, upstreams=upstreams, **kwargs).app
    assert isinstance(app, FastAPI)
    return app


def rpc(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}


HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


async def test_requires_key_401(make_client: MakeClient) -> None:
    async with gateway(app_with(make_client, None)) as http:
        missing = await http.post("/v1/mcp/orders", json=rpc("tools/list"), headers=HEADERS)
        wrong = await http.post(
            "/v1/mcp/orders",
            json=rpc("tools/list"),
            headers={**HEADERS, "Authorization": "Bearer dw_99999999_" + "x" * 43},
        )
    assert missing.status_code == wrong.status_code == 401
    assert missing.json()["error"]["type"] == "authentication_error"


async def test_unknown_server_404(make_client: MakeClient) -> None:
    async with gateway(app_with(make_client, None)) as http:
        response = await http.post(
            "/v1/mcp/payroll",
            json=rpc("tools/list"),
            headers={**HEADERS, "Authorization": f"Bearer {ACME_KEY}"},
        )
    assert response.status_code == 404
    assert response.json()["error"]["message"] == "No MCP server 'payroll' for this tenant."


async def test_other_tenants_server_404(make_client: MakeClient) -> None:
    async with gateway(app_with(make_client, None)) as http:
        response = await http.post(
            "/v1/mcp/inventory",  # globex's server, asked for with acme's key
            json=rpc("tools/list"),
            headers={**HEADERS, "Authorization": f"Bearer {ACME_KEY}"},
        )
    assert response.status_code == 404


async def test_rate_limited_429(make_client: MakeClient) -> None:
    async with (
        serving(Counters()) as upstream,
        gateway(app_with(make_client, upstream, rate_limit_key_per_minute=1)) as http,
    ):
        headers = {**HEADERS, "Authorization": f"Bearer {ACME_KEY}"}
        first = await http.post("/v1/mcp/orders", json=rpc("tools/list"), headers=headers)
        second = await http.post("/v1/mcp/orders", json=rpc("tools/list"), headers=headers)
    assert first.status_code == 200
    assert second.status_code == 429
    assert "Retry-After" in second.headers


async def test_concurrent_tenants_see_own_tools(make_client: MakeClient) -> None:
    seen: dict[str, set[str]] = {}

    async with serving(Counters()) as upstream, gateway(app_with(make_client, upstream)) as http:

        async def list_as(label: str, server: str, key: str) -> None:
            async with mcp_client(http, server, key) as client:
                for _ in range(5):
                    names = {t.name for t in (await client.list_tools()).tools}
                    seen.setdefault(label, set()).update(names)
                    await anyio.lowlevel.checkpoint()

        async with anyio.create_task_group() as group:
            group.start_soon(list_as, "acme", "orders", ACME_KEY)
            group.start_soon(list_as, "globex", "inventory", GLOBEX_KEY)
    assert seen == {"acme": {"lookup", "sleep"}, "globex": {"issue"}}


async def test_egress_blocked_upstream_is_tool_error(
    make_client: MakeClient, tmp_path: Any
) -> None:
    # The real default upstream factory (guarded client): 127.0.0.1 is refused at connect time.
    policy = (
        'teams:\n  support:\n    tools: ["local.*"]\n'
        "mcp_servers:\n  local:\n    url: http://127.0.0.1:9/mcp\n"
    )
    app = make_client(keys=KEYS, policies={"acme": policy}).app
    assert isinstance(app, FastAPI)
    async with gateway(app) as http, mcp_client(http, "local", ACME_KEY) as client:
        result = await client.call_tool("anything", {})
        listed = await client.list_tools()
    assert result.is_error
    assert result.content[0].text == (  # type: ignore[union-attr]
        "Server 'local' is not reachable under the gateway's egress policy."
    )
    assert listed.tools == []


async def test_hanging_upstream_does_not_block_other_requests(make_client: MakeClient) -> None:
    timings: dict[str, float] = {}
    async with serving(Counters()) as upstream, gateway(app_with(make_client, upstream)) as http:

        async def slow() -> None:
            async with mcp_client(http, "orders", ACME_KEY) as client:
                result = await client.call_tool("sleep", {"seconds": 30})
                timings["slow_error"] = float(result.is_error)

        async def quick() -> None:
            await anyio.sleep(0.1)
            started = time.perf_counter()
            async with mcp_client(http, "orders", ACME_KEY) as client:
                await client.call_tool("lookup", {"order_id": "KO-1"})
            timings["quick"] = time.perf_counter() - started

        async with anyio.create_task_group() as group:
            group.start_soon(slow)
            group.start_soon(quick)
    assert timings["quick"] < 0.9  # answered while the slow call was still waiting
    assert timings["slow_error"] == 1.0  # and the slow one ended at its 1 s timeout


async def test_allowlist_for_one_tenant_does_not_open_it_for_another(
    make_client: MakeClient,
) -> None:
    # The same internal URL in two tenants' policies; only acme's has the operator's exception.
    server = "mcp_servers:\n  local:\n    url: http://127.0.0.1:9/mcp\n    timeout_seconds: 2\n"
    policies = {
        "acme": 'teams:\n  support:\n    tools: ["local.*"]\n' + server,
        "globex": 'teams:\n  ops:\n    tools: ["local.*"]\n' + server,
    }
    app = make_client(
        keys=KEYS, policies=policies, egress_allowed_cidrs={"acme": ["127.0.0.0/24"]}
    ).app
    assert isinstance(app, FastAPI)
    async with gateway(app) as http:
        async with mcp_client(http, "local", ACME_KEY) as client:
            acme = await client.call_tool("anything", {})
        async with mcp_client(http, "local", GLOBEX_KEY) as client:
            globex = await client.call_tool("anything", {})
    # acme may connect (nothing listens on port 9, so the server just fails); globex may not.
    assert acme.content[0].text == "Server 'local' failed."  # type: ignore[union-attr]
    assert globex.content[0].text == (  # type: ignore[union-attr]
        "Server 'local' is not reachable under the gateway's egress policy."
    )
