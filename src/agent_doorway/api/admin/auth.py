"""``require_admin``: a valid, unrevoked admin key, or 401. Missing, malformed, unknown, revoked
and tenant keys all get the same answer: no hints about which keys exist."""

from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from agent_doorway.admin.admin_keys import AdminAuthenticator, AdminPrincipal
from agent_doorway.api.errors import GatewayError

INVALID = "Invalid admin key."
# Declares the scheme in the OpenAPI spec; the check itself is below (auto_error off, so every
# failure gets the same 401 body).
bearer = HTTPBearer(auto_error=False, scheme_name="AdminKey", description="An admin key, dwa_...")


async def require_admin(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> AdminPrincipal:
    authenticator: AdminAuthenticator = request.app.state.admin_authenticator
    raw = credentials.credentials.strip() if credentials is not None else ""
    admin = await authenticator.authenticate(raw) if raw else None
    if admin is None:
        raise GatewayError(401, "authentication", INVALID)
    request.state.admin = admin
    return admin
