"""Tenant key authentication as a FastAPI dependency."""

from fastapi import Request

from agent_doorway.api.errors import GatewayError
from agent_doorway.auth.principal import Authenticator, Principal


def _presented_key(request: Request) -> str | None:
    # The Anthropic SDK sends x-api-key; the OpenAI SDK sends Authorization: Bearer.
    if key := request.headers.get("x-api-key"):
        return key
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer":
        return None
    return token.strip() or None


async def require_principal(request: Request) -> Principal:
    key = _presented_key(request)
    authenticator: Authenticator = request.app.state.authenticator
    principal = await authenticator.authenticate(key) if key else None
    if principal is None:
        # One message for missing, malformed, unknown and revoked keys: no hints for guessers.
        raise GatewayError(401, "authentication", "Invalid API key.")
    return principal
