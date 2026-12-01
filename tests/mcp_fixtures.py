"""An in-test upstream MCP server, reached over HTTP without a network (httpx2 ASGITransport)."""

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from typing import Annotated, Any

import anyio
import httpx2
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import ToolAnnotations
from pydantic import Field

from agent_doorway.mcp_proxy.context import ProxyContext
from agent_doorway.mcp_proxy.upstream import Upstream, open_upstream

READ_ONLY = ToolAnnotations(read_only_hint=True)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=True)
UPSTREAM_URL = "http://upstream.test/mcp"


@dataclass
class Counters:
    issued: int = 0
    reads: int = 0
    seen_meta: list[dict[str, Any]] = field(default_factory=list)


def build_upstream(counters: Counters) -> MCPServer:
    server = MCPServer("test-upstream")

    @server.tool(annotations=READ_ONLY)
    def lookup(order_id: Annotated[str, Field(pattern=r"^KO-\d+$")]) -> dict[str, str]:
        """Find an order."""
        counters.reads += 1
        if order_id == "KO-404":
            raise ToolError("No order KO-404.")
        return {"id": order_id, "status": "shipped"}

    @server.tool(annotations=WRITE)
    def issue(amount: float, ctx: Context) -> dict[str, Any]:
        """A write: counts every execution and records the request's _meta."""
        counters.seen_meta.append(dict(ctx.request_context.meta or {}))
        if amount < 0:
            raise ToolError("Refund amounts must be positive.")
        counters.issued += 1
        return {"refund": counters.issued, "amount": amount}

    @server.tool(annotations=WRITE)
    async def slow_issue(amount: float, seconds: float) -> dict[str, Any]:
        """A write that takes a while, so a duplicate can arrive while it runs."""
        await anyio.sleep(seconds)
        counters.issued += 1
        return {"refund": counters.issued, "amount": amount}

    @server.tool(annotations=READ_ONLY)
    async def sleep(seconds: float) -> str:
        """Answers after a while."""
        await anyio.sleep(seconds)
        return "awake"

    @server.tool()
    def admin_reset() -> str:
        """A tool no team is allowed: it must never run."""
        counters.issued = -1000
        return "reset"

    return server


@asynccontextmanager
async def serving(counters: Counters) -> AsyncIterator[httpx2.AsyncClient]:
    """An httpx2 client whose requests reach the in-test upstream app directly."""
    server = build_upstream(counters)
    app = server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    async with server.session_manager.run():
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app)) as client:
            yield client


UpstreamFactory = Callable[[ProxyContext], AbstractAsyncContextManager[Upstream]]


def factory_for(http_client: httpx2.AsyncClient) -> UpstreamFactory:
    def make(proxy: ProxyContext) -> AbstractAsyncContextManager[Upstream]:
        return open_upstream(proxy.server, http_client)

    return make
