"""``require_admin``: a valid, unrevoked admin key, or 401. Missing, malformed, unknown, revoked
and tenant keys all get the same answer: no hints about which keys exist."""

from fastapi import Request

from agent_doorway.admin.admin_keys import AdminAuthenticator, AdminPrincipal
from agent_doorway.api.errors import GatewayError

INVALID = "Invalid admin key."


async def require_admin(request: Request) -> AdminPrincipal:
    header = request.headers.get("authorization", "")
    scheme, _, raw = header.partition(" ")
    authenticator: AdminAuthenticator = request.app.state.admin_authenticator
    admin = await authenticator.authenticate(raw.strip()) if scheme.lower() == "bearer" else None
    if admin is None:
        raise GatewayError(401, "authentication", INVALID)
    request.state.admin = admin
    return admin
