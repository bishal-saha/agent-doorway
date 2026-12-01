"""Usage reports: spend by team, model or task, and the cost of one task.

Dates are calendar days in UTC and both ends are inclusive: ``until=2026-11-30`` includes a call
made at 23:59:59 UTC that day. Unpriced calls are counted but add nothing to the cost; the report
says how many there were, so a total is never silently short.
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal

from sqlalchemy import Select, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_doorway.admin.service import _tenant
from agent_doorway.db.models import Team, UsageRecord

GroupBy = Literal["team", "model", "task"]
NO_TASK = "(none)"


@dataclass(frozen=True)
class UsageRow:
    key: str  # the team slug, model or task id this row adds up
    calls: int
    incomplete: int
    input_tokens: int
    output_tokens: int
    cost_micros: int
    unpriced_calls: int
    models: tuple[str, ...] = ()  # filled in by task_cost


def _totals(group: Any) -> Select[Any]:
    r = UsageRecord
    return select(
        group.label("key"),
        func.count().label("calls"),
        func.count().filter(r.status == "incomplete").label("incomplete"),
        func.coalesce(func.sum(r.input_tokens), 0).label("input_tokens"),
        func.coalesce(func.sum(r.output_tokens), 0).label("output_tokens"),
        func.coalesce(func.sum(r.cost_micros), 0).label("cost_micros"),
        func.sum(case((r.cost_micros.is_(None), 1), else_=0)).label("unpriced_calls"),
    )


def _row(values: Any, models: tuple[str, ...] = ()) -> UsageRow:
    return UsageRow(
        key=values.key,
        calls=int(values.calls),
        incomplete=int(values.incomplete),
        input_tokens=int(values.input_tokens),
        output_tokens=int(values.output_tokens),
        cost_micros=int(values.cost_micros),
        unpriced_calls=int(values.unpriced_calls or 0),
        models=models,
    )


def _start(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=UTC)


async def usage_report(
    session: AsyncSession,
    tenant: str,
    *,
    team: str | None = None,
    since: date | None = None,
    until: date | None = None,
    by: GroupBy = "team",
) -> list[UsageRow]:
    """One row per team, model or task, sorted by that key. Unknown tenant: NotFound."""
    tenant_row = await _tenant(session, tenant)
    group = {
        "team": Team.slug,
        "model": UsageRecord.model,
        "task": func.coalesce(UsageRecord.task_id, NO_TASK),
    }[by]
    query = (
        _totals(group)
        .join(Team, UsageRecord.team_id == Team.id)
        .where(UsageRecord.tenant_id == tenant_row.id)
    )
    if team is not None:
        query = query.where(Team.slug == team)
    if since is not None:
        query = query.where(UsageRecord.created_at >= _start(since))
    if until is not None:
        query = query.where(UsageRecord.created_at < _start(until + timedelta(days=1)))
    rows = await session.execute(query.group_by(group).order_by(group))
    return [_row(values) for values in rows]


async def task_cost(session: AsyncSession, tenant: str, task_id: str) -> UsageRow | None:
    """Everything one task cost (every call sent with that ``X-Task-Id``), or None."""
    tenant_row = await _tenant(session, tenant)
    where = (UsageRecord.tenant_id == tenant_row.id, UsageRecord.task_id == task_id)
    values = (
        await session.execute(
            _totals(UsageRecord.task_id).where(*where).group_by(UsageRecord.task_id)
        )
    ).first()
    if values is None:
        return None
    models = await session.execute(
        select(UsageRecord.model).where(*where).distinct().order_by(UsageRecord.model)
    )
    return _row(values, tuple(models.scalars()))
