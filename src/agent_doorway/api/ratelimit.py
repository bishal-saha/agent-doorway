"""Rate limits per API key and per tenant, as a FastAPI dependency that runs after auth."""

import math
from typing import Annotated

from fastapi import Depends, Request

from agent_doorway.api.audit import remember_principal
from agent_doorway.api.auth import require_principal
from agent_doorway.api.errors import GatewayError
from agent_doorway.auth.principal import Principal
from agent_doorway.config import Settings
from agent_doorway.policy.store import PolicyStore
from agent_doorway.reliability.ratelimit import RateLimiter


def _pick(policy_value: int | None, setting: int) -> int:
    return setting if policy_value is None else policy_value


async def enforce_rate_limit(
    request: Request, principal: Annotated[Principal, Depends(require_principal)]
) -> Principal:
    """Take one token from the key's bucket, then the tenant's. 0 per minute disables a limit.

    The tenant's policy can set its own limits; where it doesn't, the gateway-wide settings apply.
    """
    settings: Settings = request.app.state.settings
    limiter: RateLimiter = request.app.state.limiter
    policies: PolicyStore = request.app.state.policies
    limits = policies.get(principal.tenant_slug).rate_limits
    key_limit = _pick(limits.key_per_minute, settings.rate_limit_key_per_minute)
    tenant_limit = _pick(limits.tenant_per_minute, settings.rate_limit_tenant_per_minute)
    buckets = [
        (f"key:{principal.key_id}", key_limit, "API key"),
        (f"tenant:{principal.tenant_id}", tenant_limit, "tenant"),
    ]
    for bucket, per_minute, label in buckets:
        if per_minute <= 0:
            continue
        decision = await limiter.hit(bucket, per_minute, 60.0)
        if not decision.allowed:
            retry_after = max(1, math.ceil(decision.retry_after_seconds))
            raise GatewayError(
                429,
                "rate_limit",
                f"Rate limit for this {label} exceeded. Retry after {retry_after} s.",
                headers={"Retry-After": str(retry_after)},
            )
    remember_principal(request, principal)  # from here on, refusals are audited
    return principal
