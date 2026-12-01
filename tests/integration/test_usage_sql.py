"""Usage records in a real Postgres."""

from collections.abc import AsyncIterator

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent_doorway.admin import service
from agent_doorway.db.engine import make_engine, make_sessionmaker
from agent_doorway.db.migrate import upgrade
from agent_doorway.db.models import UsageRecord
from agent_doorway.metering.usage import SqlUsageRecorder, UsageEvent

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


@pytest.fixture
async def sessions(database_url: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    await upgrade(database_url)
    engine = make_engine(database_url)
    yield make_sessionmaker(engine)
    await engine.dispose()


async def make_key(sessions: async_sessionmaker[AsyncSession]) -> service.CreatedKey:
    async with sessions.begin() as session:
        await service.create_tenant(session, "acme", "Acme")
        await service.create_team(session, "acme", "support")
        return await service.create_key(session, "acme", "support", "metering")


async def test_sql_recorder_inserts(sessions: async_sessionmaker[AsyncSession]) -> None:
    key = await make_key(sessions)
    async with sessions() as session:
        principal = await service.SqlAuthenticator(sessions).authenticate(key.raw)
    assert principal is not None
    recorder = SqlUsageRecorder(sessions)
    await recorder.record(
        UsageEvent(
            tenant_id=principal.tenant_id,
            team_id=principal.team_id,
            key_id=principal.key_id,
            task_id="ticket-42",
            provider="mock",
            requested_model="smart",
            model="mock",
            input_tokens=4,
            output_tokens=7,
            cost_micros=18_000,
            price_version="2026-12-01",
            status="complete",
            streamed=True,
        )
    )
    async with sessions() as session:
        rows = (await session.execute(select(UsageRecord))).scalars().all()
    assert len(rows) == 1
    row = rows[0]
    assert (row.task_id, row.model, row.cost_micros, row.status, row.streamed) == (
        "ticket-42",
        "mock",
        18_000,
        "complete",
        True,
    )
    assert row.created_at is not None
