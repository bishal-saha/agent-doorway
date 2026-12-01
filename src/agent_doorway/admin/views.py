"""Read models for the admin API and the console: budgets and recent blocks."""

import uuid
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_doorway.admin.service import _tenant
from agent_doorway.audit.chain import AuditRow
from agent_doorway.audit.log import from_db
from agent_doorway.db.models import AuditEvent, Team, UsageRecord
from agent_doorway.metering.spend import month_range
from agent_doorway.policy.store import PolicyStore

MICROS = Decimal(1_000_000)


@dataclass(frozen=True)
class BudgetRow:
    team: str
    monthly_usd: Decimal
    warn_at: Decimal
    spent_usd: Decimal
    used_pct: int


async def _spent(session: AsyncSession, team_id: uuid.UUID, month: str) -> int:
    start, end = month_range(month)
    total = await session.scalar(
        select(func.coalesce(func.sum(UsageRecord.cost_micros), 0)).where(
            UsageRecord.team_id == team_id,
            UsageRecord.created_at >= start,
            UsageRecord.created_at < end,
        )
    )
    return int(total or 0)


async def budgets(
    session: AsyncSession, store: PolicyStore, tenant_slug: str, month: str
) -> list[BudgetRow]:
    """Every team of the tenant with a budget in its policy, and what it has spent this month."""
    tenant = await _tenant(session, tenant_slug)
    policy = store.get(tenant.slug)
    teams = await session.scalars(
        select(Team).where(Team.tenant_id == tenant.id).order_by(Team.slug)
    )
    rows = []
    for team in teams:
        team_policy = policy.teams.get(team.slug)
        budget = team_policy.budget if team_policy is not None else None
        if budget is None:
            continue
        spent = Decimal(await _spent(session, team.id, month)) / MICROS
        used = int(spent * 100 / budget.monthly_usd)
        rows.append(BudgetRow(team.slug, budget.monthly_usd, budget.warn_at, spent, used))
    return rows


async def recent_blocks(session: AsyncSession, tenant_slug: str, limit: int) -> list[AuditRow]:
    """The tenant's latest audit rows whose decision was "block", newest first."""
    tenant = await _tenant(session, tenant_slug)
    found = await session.scalars(
        select(AuditEvent)
        .where(AuditEvent.tenant_id == tenant.id, AuditEvent.action == "block")
        .order_by(AuditEvent.seq.desc())
        .limit(limit)
    )
    return [from_db(event) for event in found]
