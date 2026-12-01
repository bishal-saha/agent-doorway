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


# ---- reports ---------------------------------------------------------------------------------

import uuid  # noqa: E402
from datetime import UTC, date, datetime  # noqa: E402

from agent_doorway.admin.service import NotFound  # noqa: E402
from agent_doorway.metering.report import task_cost, usage_report  # noqa: E402


async def seed(sessions: async_sessionmaker[AsyncSession]) -> None:
    """acme/support: 3 calls (2 on task t-1, one of them incomplete); acme/finance: 1 call on
    an unpriced model; on 30 Nov 23:59:59 UTC and 1 Dec 00:00:00 UTC to test the boundary."""
    async with sessions.begin() as session:
        await service.create_tenant(session, "acme", "Acme")
        await service.create_tenant(session, "other", "Other")
        for team in ("support", "finance"):
            await service.create_team(session, "acme", team)
        await service.create_team(session, "other", "support")
        support = await service.create_key(session, "acme", "support", "k1")
        finance = await service.create_key(session, "acme", "finance", "k2")
        elsewhere = await service.create_key(session, "other", "support", "k3")
    auth = service.SqlAuthenticator(sessions)
    p_support = await auth.authenticate(support.raw)
    p_finance = await auth.authenticate(finance.raw)
    p_other = await auth.authenticate(elsewhere.raw)
    assert p_support and p_finance and p_other
    nov = datetime(2026, 11, 30, 23, 59, 59, tzinfo=UTC)
    dec = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)

    def record(
        p: Any,
        when: datetime,
        task: str | None,
        model: str,
        cost: int | None,
        status: str = "complete",
    ) -> UsageRecord:
        return UsageRecord(
            id=uuid.uuid4(),
            created_at=when,
            tenant_id=p.tenant_id,
            team_id=p.team_id,
            key_id=p.key_id,
            task_id=task,
            provider="mock",
            requested_model=model,
            model=model,
            input_tokens=4,
            output_tokens=7,
            cost_micros=cost,
            price_version="v",
            status=status,
            streamed=False,
        )

    async with sessions.begin() as session:
        session.add_all(
            [
                record(p_support, nov, "t-1", "mock", 18_000),
                record(p_support, dec, "t-1", "mock", 18_000, status="incomplete"),
                record(p_support, dec, None, "mock-slow", 18_000),
                record(p_finance, dec, "t-2", "gpt-x", None),
                record(p_other, dec, "t-1", "mock", 99_000),  # another tenant: never counted
            ]
        )


from typing import Any  # noqa: E402


async def test_report_by_team_model_task(sessions: async_sessionmaker[AsyncSession]) -> None:
    await seed(sessions)
    async with sessions() as session:
        by_team = await usage_report(session, "acme", by="team")
        by_model = await usage_report(session, "acme", by="model")
        by_task = await usage_report(session, "acme", by="task", team="support")
    assert [(r.key, r.calls, r.incomplete, r.cost_micros, r.unpriced_calls) for r in by_team] == [
        ("finance", 1, 0, 0, 1),
        ("support", 3, 1, 54_000, 0),
    ]
    assert [(r.key, r.calls) for r in by_model] == [("gpt-x", 1), ("mock", 2), ("mock-slow", 1)]
    assert [(r.key, r.calls, r.input_tokens, r.output_tokens) for r in by_task] == [
        ("(none)", 1, 4, 7),
        ("t-1", 2, 8, 14),
    ]


async def test_report_since_until(sessions: async_sessionmaker[AsyncSession]) -> None:
    await seed(sessions)
    async with sessions() as session:
        november = await usage_report(session, "acme", until=date(2026, 11, 30), by="team")
        december = await usage_report(session, "acme", since=date(2026, 12, 1), by="team")
    assert [(r.key, r.calls) for r in november] == [("support", 1)]  # 23:59:59 is still 30 Nov
    assert [(r.key, r.calls) for r in december] == [("finance", 1), ("support", 2)]


async def test_task_cost(sessions: async_sessionmaker[AsyncSession]) -> None:
    await seed(sessions)
    async with sessions() as session:
        t1 = await task_cost(session, "acme", "t-1")
        missing = await task_cost(session, "acme", "nope")
        with pytest.raises(NotFound):
            await task_cost(session, "ghost", "t-1")
    assert t1 is not None
    assert (t1.calls, t1.incomplete, t1.cost_micros, t1.models) == (2, 1, 36_000, ("mock",))
    assert missing is None
