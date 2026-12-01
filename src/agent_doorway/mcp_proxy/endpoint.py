"""/v1/mcp/{server}: the HTTP door in front of the proxy MCP server.

Before the MCP SDK sees a request: the API key is checked (401), the key's and tenant's rate limits
are taken (429), and the server name is looked up in the caller's tenant policy (404 if that tenant
has no such server, so one tenant can't probe another's names). Then the caller and server are put
in ``current_proxy`` for the handlers, and the request goes to the SDK's session manager.

The SDK's DNS-rebinding Host check is off: it protects unauthenticated local servers from web
pages, and this endpoint refuses anything without a Bearer key, which a web page can't send to
another site without CORS (ADR 0007).
"""

from fastapi.responses import JSONResponse
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from agent_doorway.api.auth import require_principal
from agent_doorway.api.errors import GatewayError, openai_error_body
from agent_doorway.api.ratelimit import enforce_rate_limit
from agent_doorway.mcp_proxy.context import ProxyContext, current_proxy
from agent_doorway.policy.store import PolicyStore


class McpEndpoint:
    def __init__(self, handler: ASGIApp) -> None:
        self._handler = handler

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        try:
            principal = await require_principal(request)
            await enforce_rate_limit(request, principal)
            store: PolicyStore = request.app.state.policies
            policy = store.get(principal.tenant_slug)
            name = str(request.path_params["server"])
            server = policy.mcp_servers.get(name)
            if server is None:
                raise GatewayError(404, "not_found", f"No MCP server {name!r} for this tenant.")
        except GatewayError as error:
            body = openai_error_body(error.kind, error.message)
            response = JSONResponse(body, status_code=error.status, headers=error.headers)
            await response(scope, receive, send)
            return
        token = current_proxy.set(ProxyContext(principal, policy, name, server))
        try:
            await self._handler(scope, receive, send)
        finally:
            current_proxy.reset(token)
