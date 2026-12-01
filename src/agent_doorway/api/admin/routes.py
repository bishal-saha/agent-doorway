"""Admin API routes. Each one calls a service-layer function in one transaction, the same
functions the CLI and the console use; none touches the database directly (ADR 0011)."""

from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from agent_doorway.admin import service
from agent_doorway.admin.admin_keys import AdminPrincipal
from agent_doorway.api.admin.auth import require_admin
from agent_doorway.api.admin.schemas import (
    CreatedKeyOut,
    KeyIn,
    KeyOut,
    TeamIn,
    TeamOut,
    TenantIn,
    TenantOut,
)
from agent_doorway.api.errors import GatewayError
from agent_doorway.audit.log import AuditUnavailable

router = APIRouter(prefix="/admin/api/v1", tags=["admin"])
Admin = Annotated[AdminPrincipal, Depends(require_admin)]
CHANGE_NOT_MADE = (
    "The audit log can't be written right now, so the change was not made. Try again later."
)


async def in_transaction[T](request: Request, work: Callable[[AsyncSession], Awaitable[T]]) -> T:
    """Run one service call in one transaction; service errors become the API's error shapes."""
    sessions = request.app.state.sessions
    try:
        async with sessions.begin() as session:
            return await work(session)
    except service.NotFound as error:
        raise GatewayError(404, "not_found", str(error)) from None
    except service.AlreadyExists as error:
        raise GatewayError(409, "conflict", str(error)) from None
    except service.AdminError as error:
        raise GatewayError(400, "invalid_request", str(error)) from None
    except AuditUnavailable:
        raise GatewayError(503, "audit_unavailable", CHANGE_NOT_MADE) from None


class WhoAmI(BaseModel):
    prefix: str
    name: str


@router.get("/whoami", response_model=WhoAmI)
async def whoami(admin: Admin) -> WhoAmI:
    """The admin key making the request."""
    return WhoAmI(prefix=admin.prefix, name=admin.name)


@router.get("/tenants", response_model=list[TenantOut])
async def list_tenants(request: Request, admin: Admin) -> list[TenantOut]:
    found = await in_transaction(request, service.list_tenants)
    return [TenantOut(slug=t.slug, name=t.name) for t in found]


@router.post("/tenants", response_model=TenantOut, status_code=201)
async def create_tenant(request: Request, admin: Admin, body: TenantIn) -> TenantOut:
    t = await in_transaction(request, lambda s: service.create_tenant(s, body.slug, body.name))
    return TenantOut(slug=t.slug, name=t.name)


@router.get("/tenants/{tenant}/teams", response_model=list[TeamOut])
async def list_teams(request: Request, admin: Admin, tenant: str) -> list[TeamOut]:
    found = await in_transaction(request, lambda s: service.list_teams(s, tenant))
    return [TeamOut(tenant=t.tenant_slug, slug=t.slug) for t in found]


@router.post("/tenants/{tenant}/teams", response_model=TeamOut, status_code=201)
async def create_team(request: Request, admin: Admin, tenant: str, body: TeamIn) -> TeamOut:
    t = await in_transaction(request, lambda s: service.create_team(s, tenant, body.slug))
    return TeamOut(tenant=t.tenant_slug, slug=t.slug)


@router.get("/tenants/{tenant}/keys", response_model=list[KeyOut])
async def list_keys(request: Request, admin: Admin, tenant: str) -> list[KeyOut]:
    found = await in_transaction(request, lambda s: service.list_keys(s, tenant))
    return [
        KeyOut(
            prefix=k.prefix,
            name=k.name,
            team=k.team_slug,
            created_at=k.created_at,
            revoked_at=k.revoked_at,
        )
        for k in found
    ]


@router.post("/tenants/{tenant}/keys", response_model=CreatedKeyOut, status_code=201)
async def create_key(request: Request, admin: Admin, tenant: str, body: KeyIn) -> CreatedKeyOut:
    """Create a tenant API key. The raw key is in this response only: store it now."""
    k = await in_transaction(
        request, lambda s: service.create_key(s, tenant, body.team, body.name, actor=admin)
    )
    return CreatedKeyOut(prefix=k.prefix, key=k.raw, tenant=k.tenant_slug, team=k.team_slug)


@router.delete("/keys/{prefix}", status_code=204, response_class=Response)
async def revoke_key(request: Request, admin: Admin, prefix: str) -> Response:
    await in_transaction(request, lambda s: service.revoke_key(s, prefix, actor=admin))
    return Response(status_code=204)
