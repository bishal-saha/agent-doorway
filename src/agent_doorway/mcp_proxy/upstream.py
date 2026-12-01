"""One connection to an upstream MCP server, for one proxied request.

Stateless and simple: each request opens a session (the gateway's guarded HTTP client underneath,
so egress rules apply), lists the tools once and makes at most one call. Errors are sorted into
three kinds the proxy can explain without forwarding upstream text: egress, timeout, failed.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Literal

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp_types import CallToolResult, Tool

from agent_doorway.egress.policy import EgressBlocked
from agent_doorway.policy.model import McpServer

UpstreamErrorKind = Literal["egress", "timeout", "failed"]


class UpstreamError(Exception):
    def __init__(self, kind: UpstreamErrorKind, rule: str | None = None) -> None:
        super().__init__(kind)
        self.kind = kind
        self.rule = rule


def classify(exc: BaseException) -> UpstreamError:
    """Look through exception groups and causes for the reason a call failed."""
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, EgressBlocked):
            return UpstreamError("egress", current.rule)
        if isinstance(current, TimeoutError | httpx2.TimeoutException):
            return UpstreamError("timeout")
        if isinstance(current, BaseExceptionGroup):
            stack.extend(current.exceptions)
        for linked in (current.__cause__, current.__context__):
            if linked is not None:
                stack.append(linked)
    return UpstreamError("failed")


class Upstream:
    def __init__(self, client: Client) -> None:
        self._client = client
        self._tools: dict[str, Tool] | None = None

    async def tools(self) -> dict[str, Tool]:
        if self._tools is None:
            self._tools = {tool.name: tool for tool in (await self._client.list_tools()).tools}
        return self._tools

    async def call(
        self, name: str, arguments: dict[str, Any], meta: dict[str, Any] | None = None
    ) -> CallToolResult:
        return await self._client.call_tool(name, arguments, meta=meta)  # type: ignore[arg-type]


@asynccontextmanager
async def open_upstream(
    server: McpServer, http_client: httpx2.AsyncClient
) -> AsyncIterator[Upstream]:
    """A session to ``server`` over ``http_client`` (the guarded client in production)."""
    transport = streamable_http_client(server.url, http_client=http_client)
    async with Client(transport) as client:
        yield Upstream(client)
