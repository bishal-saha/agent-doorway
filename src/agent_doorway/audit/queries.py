"""Audit reads for the CLI, on a session (the request path uses ``AuditLog``)."""

import uuid
from collections.abc import AsyncIterator

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_doorway.admin.service import NotFound
from agent_doorway.audit.chain import GENESIS, AuditRow
from agent_doorway.audit.log import from_db
from agent_doorway.db.models import AuditEvent, AuditHead, Tenant


async def tenant_id(session: AsyncSession, slug: str) -> uuid.UUID:
    found = await session.scalar(select(Tenant.id).where(Tenant.slug == slug))
    if found is None:
        raise NotFound(f"No tenant {slug!r}.")
    return found


async def tenant_rows(
    session: AsyncSession, tenant_id: uuid.UUID, task_id: str | None = None
) -> AsyncIterator[AuditRow]:
    """The tenant's rows in seq order, streamed (a chain can be long)."""
    query = select(AuditEvent).where(AuditEvent.tenant_id == tenant_id)
    if task_id is not None:
        query = query.where(AuditEvent.task_id == task_id)
    result = await session.stream_scalars(
        query.order_by(AuditEvent.seq).execution_options(yield_per=500)
    )
    async for event in result:
        yield from_db(event)


async def latest_rows(
    session: AsyncSession, tenant_id: uuid.UUID, limit: int, task_id: str | None = None
) -> list[AuditRow]:
    """The newest ``limit`` rows, oldest first: an index range, never the whole chain."""
    query = select(AuditEvent).where(AuditEvent.tenant_id == tenant_id)
    if task_id is not None:
        query = query.where(AuditEvent.task_id == task_id)
    found = await session.scalars(query.order_by(AuditEvent.seq.desc()).limit(limit))
    return [from_db(event) for event in reversed(list(found))]


async def head(session: AsyncSession, tenant_id: uuid.UUID) -> tuple[int, str]:
    found = await session.get(AuditHead, tenant_id)
    return (found.seq, found.row_hash) if found is not None else (0, GENESIS)
