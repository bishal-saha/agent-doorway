"""The gateway's own MCP server: what an agent sees at /v1/mcp/<server>.

``tools/list`` shows only the tools the caller's team may use. ``tools/call`` is decided here,
before anything is forwarded, in this order: allowed for the team (deny-by-default) → exists on the
upstream → arguments match the tool's schema (time-boxed, fail closed) → forwarded, within the
server's timeout. A refusal is a tool-level error (``is_error``) so the agent's model can read it
and adapt; upstream transport errors are reported in the gateway's words, never the upstream's.
Log lines carry names and rule ids, never arguments or results.
"""

import hashlib
import logging
import re
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager

import anyio
from mcp.server import Server, ServerRequestContext
from mcp_types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
)

from agent_doorway.mcp_proxy.context import ProxyContext, current_proxy
from agent_doorway.mcp_proxy.idempotency import IdempotencyStore
from agent_doorway.mcp_proxy.upstream import Upstream, UpstreamError, classify
from agent_doorway.policy.decide import tool_allowed
from agent_doorway.policy.model import McpServer
from agent_doorway.policy.safe_schema import SchemaProblem, first_error

log = logging.getLogger(__name__)

UpstreamFactory = Callable[[McpServer], AbstractAsyncContextManager[Upstream]]
IDEMPOTENCY_KEY = re.compile(r"[!-~]{1,128}")  # visible ASCII, no spaces


def refusal(text: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)


def _log(proxy: ProxyContext, tool: str, action: str, rule: str = "-") -> None:
    p = proxy.principal
    log.info(
        "mcp tenant=%s team=%s server=%s tool=%s action=%s rule=%s",
        p.tenant_slug,
        p.team_slug,
        proxy.server_name,
        tool,
        action,
        rule,
    )


def _upstream_problem(proxy: ProxyContext, tool: str, error: UpstreamError) -> CallToolResult:
    name = proxy.server_name
    if error.kind == "timeout":
        _log(proxy, tool, "error", "mcp.timeout")
        return refusal(f"Server {name!r} did not answer within {proxy.server.timeout_seconds:g} s.")
    if error.kind == "egress":
        _log(proxy, tool, "block", "egress.blocked")
        return refusal(f"Server {name!r} is not reachable under the gateway's egress policy.")
    _log(proxy, tool, "error", "mcp.upstream_failed")
    return refusal(f"Server {name!r} failed.")


def _store_key(proxy: ProxyContext, tool: str, key: str) -> str:
    raw = f"{proxy.principal.tenant_slug}|{proxy.server_name}|{tool}|{key}"
    return hashlib.sha256(raw.encode()).hexdigest()


def build_server(upstreams: UpstreamFactory, store: IdempotencyStore | None = None) -> Server:
    """``store`` deduplicates write calls that carry an idempotency key; None turns that off."""

    async def list_tools(
        ctx: ServerRequestContext, params: PaginatedRequestParams | None
    ) -> ListToolsResult:
        proxy = current_proxy.get()
        p = proxy.principal
        try:
            with anyio.fail_after(proxy.server.timeout_seconds):
                async with upstreams(proxy.server) as upstream:
                    tools = await upstream.tools()
        except Exception as exc:  # any upstream trouble: offer no tools
            _upstream_problem(proxy, "*", classify(exc))
            return ListToolsResult(tools=[])
        allowed = [
            tool
            for tool in tools.values()
            if tool_allowed(
                proxy.policy, p.tenant_slug, p.team_slug, proxy.server_name, tool.name
            ).allowed
        ]
        return ListToolsResult(tools=allowed)

    async def call_tool(ctx: ServerRequestContext, params: CallToolRequestParams) -> CallToolResult:
        proxy = current_proxy.get()
        p = proxy.principal
        name, arguments = params.name, dict(params.arguments or {})
        qualified = f"{proxy.server_name}.{name}"
        decision = tool_allowed(proxy.policy, p.tenant_slug, p.team_slug, proxy.server_name, name)
        if not decision.allowed:
            _log(proxy, name, "block", decision.rule or "tools")
            return refusal(
                f"Tool {qualified!r} is not allowed for team {p.tenant_slug}/{p.team_slug}."
            )
        key: str | None = None
        if params.meta and "idempotency-key" in params.meta:
            raw = params.meta["idempotency-key"]  # type: ignore[typeddict-item]
            if not isinstance(raw, str) or not IDEMPOTENCY_KEY.fullmatch(raw):
                _log(proxy, name, "block", "mcp.idempotency_key")
                return refusal("Idempotency keys are 1-128 visible ASCII characters.")
            key = raw
        try:
            with anyio.fail_after(proxy.server.timeout_seconds):
                async with upstreams(proxy.server) as upstream:
                    tool = (await upstream.tools()).get(name)
                    if tool is None:
                        _log(proxy, name, "block", "mcp.unknown_tool")
                        return refusal(
                            f"Tool {qualified!r} does not exist on server {proxy.server_name!r}."
                        )
                    try:
                        error = first_error(tool.input_schema, arguments)
                    except SchemaProblem:
                        _log(proxy, name, "block", "mcp.tool_schema")
                        return refusal(f"The schema of tool {qualified!r} can't be applied safely.")
                    if error is not None:
                        place = "/".join(str(part) for part in list(error.schema_path)[:-1])
                        where = f"schema {place or '(root)'} fails {str(error.validator)!r}"
                        _log(proxy, name, "block", "mcp.tool_arguments")
                        return refusal(f"Invalid arguments for tool {qualified!r}: {where}.")
                    forward = {"idempotency-key": key} if key is not None else None
                    read_only = tool.annotations is not None and tool.annotations.read_only_hint
                    if store is None or key is None or read_only:
                        result = await upstream.call(name, arguments, forward)
                    else:
                        stored = _store_key(proxy, name, key)
                        state = await store.begin(stored)
                        if state == "pending":
                            _log(proxy, name, "block", "mcp.idempotency_pending")
                            return refusal(
                                "A call with this idempotency key is already in progress."
                            )
                        if isinstance(state, CallToolResult):
                            _log(proxy, name, "replay")
                            return state
                        try:
                            result = await upstream.call(name, arguments, forward)
                        except BaseException:
                            # Timeouts arrive as cancellation: release the key even then.
                            with anyio.CancelScope(shield=True):
                                await store.abandon(stored)
                            raise
                        if result.is_error:
                            await store.abandon(stored)  # a failed write may be retried
                        else:
                            await store.finish(stored, result)
        except Exception as exc:  # reported in the gateway's words, below
            return _upstream_problem(proxy, name, classify(exc))
        _log(proxy, name, "allow")
        return result

    return Server("agent-doorway", on_list_tools=list_tools, on_call_tool=call_tool)
