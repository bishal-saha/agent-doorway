"""Who is calling, and which of their servers: set per request by the endpoint, read by handlers.

The MCP SDK runs each handler in a copy of the context its message was sent from, so a contextvar
set by the endpoint before handing the request to the SDK is visible inside the handler, and two
concurrent requests never see each other's value.
"""

from contextvars import ContextVar
from dataclasses import dataclass

from agent_doorway.auth.principal import Principal
from agent_doorway.policy.model import McpServer, Policy


@dataclass(frozen=True)
class ProxyContext:
    principal: Principal
    policy: Policy
    server_name: str
    server: McpServer


current_proxy: ContextVar[ProxyContext] = ContextVar("current_proxy")
