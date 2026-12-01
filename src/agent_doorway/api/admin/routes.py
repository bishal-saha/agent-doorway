"""Admin API routes. Each one calls a service-layer function in one transaction, the same
functions the CLI and the console use; none touches the database directly (ADR 0011)."""

from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from agent_doorway.admin import policies, service, views
from agent_doorway.admin.admin_keys import AdminPrincipal
from agent_doorway.api.admin.auth import require_admin
from agent_doorway.api.admin.schemas import (
    ApplyIn,
    ApplyOut,
    AuditRowOut,
    BudgetOut,
    CreatedKeyOut,
    KeyIn,
    KeyOut,
    PolicyOut,
    ProblemOut,
    PurgeIn,
    PurgeOut,
    TeamIn,
    TeamOut,
    TenantIn,
    TenantOut,
    UsageOut,
    ValidateIn,
    ValidateOut,
    VerifyOut,
)
from agent_doorway.api.errors import GatewayError
from agent_doorway.audit import bodies, queries
from agent_doorway.audit import verify as verify_module
from agent_doorway.audit.chain import AuditRow
from agent_doorway.audit.log import AuditUnavailable
from agent_doorway.config import Settings
from agent_doorway.metering import report
from agent_doorway.metering.prices import usd
from agent_doorway.metering.report import GroupBy, UsageRow
from agent_doorway.metering.spend import month_key
from agent_doorway.policy.store import PolicyStore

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
    except service.StorageError as error:
        raise GatewayError(503, "audit_unavailable", str(error)) from None
    except (service.AlreadyExists, service.Conflict) as error:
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


def _policy_dir(request: Request) -> Path | None:
    store: PolicyStore = request.app.state.policies
    return store.directory


@router.get("/tenants/{tenant}/policy", response_model=PolicyOut)
async def get_policy(request: Request, admin: Admin, tenant: str) -> PolicyOut:
    try:
        text = policies.get_policy_text(_policy_dir(request), tenant)
    except service.StorageError as error:
        raise GatewayError(503, "audit_unavailable", str(error)) from None
    except service.AdminError as error:
        raise GatewayError(400, "invalid_request", str(error)) from None
    return PolicyOut(tenant=tenant, yaml=text)


@router.post("/policies/validate", response_model=ValidateOut)
async def validate_policy(admin: Admin, body: ValidateIn) -> ValidateOut:
    """Validate a policy without applying it. Errors name the place, never the value."""
    errors = policies.validate_policy(body.yaml, body.tenant)
    return ValidateOut(valid=not errors, errors=errors)


@router.put("/tenants/{tenant}/policy", response_model=ApplyOut)
async def apply_policy(request: Request, admin: Admin, tenant: str, body: ApplyIn) -> ApplyOut:
    """Validate, record in the tenant's audit chain, and replace the policy file atomically."""
    now = datetime.now(UTC)
    digest = await in_transaction(
        request,
        lambda s: policies.apply_policy(s, _policy_dir(request), tenant, body.yaml, admin, now),
    )
    return ApplyOut(sha256=digest)


def _usage(row: UsageRow) -> UsageOut:
    return UsageOut(
        key=row.key,
        calls=row.calls,
        incomplete=row.incomplete,
        input_tokens=row.input_tokens,
        output_tokens=row.output_tokens,
        unpriced_calls=row.unpriced_calls,
        cost_usd=usd(row.cost_micros),
        models=list(row.models),
    )


@router.get("/tenants/{tenant}/usage", response_model=list[UsageOut])
async def usage(
    request: Request,
    admin: Admin,
    tenant: str,
    by: GroupBy = "team",
    team: str | None = None,
    since: date | None = None,
    until: date | None = None,
) -> list[UsageOut]:
    rows = await in_transaction(
        request,
        lambda s: report.usage_report(s, tenant, team=team, since=since, until=until, by=by),
    )
    return [_usage(row) for row in rows]


@router.get("/tenants/{tenant}/tasks/{task_id}", response_model=UsageOut)
async def task(request: Request, admin: Admin, tenant: str, task_id: str) -> UsageOut:
    found = await in_transaction(request, lambda s: report.task_cost(s, tenant, task_id))
    if found is None:
        raise GatewayError(404, "not_found", f"No usage recorded for task {task_id!r}.")
    return _usage(found)


@router.get("/tenants/{tenant}/budgets", response_model=list[BudgetOut])
async def budgets(request: Request, admin: Admin, tenant: str) -> list[BudgetOut]:
    month = month_key(datetime.now(UTC))
    rows = await in_transaction(
        request, lambda s: views.budgets(s, request.app.state.policies, tenant, month)
    )
    return [
        BudgetOut(
            team=r.team,
            monthly_usd=r.monthly_usd,
            warn_at=r.warn_at,
            spent_usd=r.spent_usd,
            used_pct=r.used_pct,
        )
        for r in rows
    ]


def audit_out(row: AuditRow) -> AuditRowOut:
    return AuditRowOut(
        seq=row.seq,
        created_at=row.created_at,
        event=row.event,
        team_id=row.team_id,
        key_prefix=row.key_prefix,
        task_id=row.task_id,
        model=row.model,
        tool=row.tool,
        action=row.action,
        status_code=row.status_code,
        input_tokens=row.input_tokens,
        output_tokens=row.output_tokens,
        cost_micros=row.cost_micros,
        rules=list(row.rules),
        prompt_sha256=row.prompt_sha256[:12] if row.prompt_sha256 else None,
        response_sha256=row.response_sha256[:12] if row.response_sha256 else None,
        detail=row.detail,
    )


@router.get("/tenants/{tenant}/blocks", response_model=list[AuditRowOut])
async def blocks(
    request: Request, admin: Admin, tenant: str, limit: Annotated[int, Query(ge=1, le=500)] = 50
) -> list[AuditRowOut]:
    rows = await in_transaction(request, lambda s: views.recent_blocks(s, tenant, limit))
    return [audit_out(r) for r in rows]


@router.get("/tenants/{tenant}/audit", response_model=list[AuditRowOut])
async def audit_rows(
    request: Request,
    admin: Admin,
    tenant: str,
    last: Annotated[int, Query(ge=1, le=500)] = 50,
    task_id: str | None = None,
) -> list[AuditRowOut]:
    async def work(session: AsyncSession) -> list[AuditRow]:
        found = await queries.tenant_id(session, tenant)
        return await queries.latest_rows(session, found, last, task_id)

    return [audit_out(r) for r in await in_transaction(request, work)]


@router.post("/tenants/{tenant}/audit/verify", response_model=VerifyOut)
async def verify(request: Request, admin: Admin, tenant: str) -> VerifyOut:
    """The same check as `doorway audit verify` (one implementation, audit/verify.py)."""
    settings: Settings = request.app.state.settings
    result = await in_transaction(
        request,
        lambda s: verify_module.verify_tenant(
            s,
            tenant,
            checkpoint_dir=settings.checkpoint_dir,
            public_key=verify_module.public_key_file(settings),
            grace=timedelta(hours=1),
            now=datetime.now(UTC),
        ),
    )
    return VerifyOut(
        ok=not result.tampered,
        rows=result.report.rows,
        head_seq=result.report.head_seq,
        problems=[ProblemOut(seq=p.seq, kind=p.kind, detail=p.detail) for p in result.problems],
        unfinished_calls=len(result.report.unfinished),
        checkpoints=result.checkpoints,
        latest_checkpoint=result.latest_checkpoint,
        checkpoints_checked=result.checkpoints_checked,
    )


@router.post("/tenants/{tenant}/bodies/purge", response_model=PurgeOut)
async def purge(request: Request, admin: Admin, tenant: str, body: PurgeIn) -> PurgeOut:
    """Erase captured bodies (and record the purge in the tenant's audit chain)."""

    async def work(session: AsyncSession) -> int:
        found = await queries.tenant_id(session, tenant)
        now = datetime.now(UTC)
        return await bodies.purge_in_session(
            session, found, body.task_id, body.before, now, actor=admin
        )

    return PurgeOut(purged=await in_transaction(request, work))
