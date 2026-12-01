"""Both demo servers over streamable HTTP: /orders/mcp and /refunds/mcp on port 8000.

Stateless and plain-JSON responses, so a gateway (or curl) can call them without sessions. Only
the Compose service name and localhost are accepted as Host, which is the SDK's DNS-rebinding
protection.
"""

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager

import uvicorn
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.routing import Mount

from kestrel_mcp.orders import build_orders
from kestrel_mcp.refunds import build_refunds

SECURITY = TransportSecuritySettings(
    enable_dns_rebinding_protection=True,
    allowed_hosts=["kestrel-mcp:*", "localhost:*", "127.0.0.1:*"],
)


def build_app() -> Starlette:
    servers = {"orders": build_orders(), "refunds": build_refunds()}
    mounts = [
        Mount(
            f"/{name}",
            app=server.streamable_http_app(
                streamable_http_path="/mcp",
                stateless_http=True,
                json_response=True,
                transport_security=SECURITY,
            ),
        )
        for name, server in servers.items()
    ]

    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        # A mounted app's own lifespan doesn't run, so start each session manager here.
        async with AsyncExitStack() as stack:
            for server in servers.values():
                await stack.enter_async_context(server.session_manager.run())
            yield

    return Starlette(routes=mounts, lifespan=lifespan)


def main() -> None:
    uvicorn.run(build_app(), host="0.0.0.0", port=8000)  # noqa: S104  # a container's port


if __name__ == "__main__":
    main()
