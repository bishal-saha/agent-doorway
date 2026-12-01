"""Captured bodies in a real Postgres: saved, shown, purged with an audit row in the same
transaction, expired by retention."""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent_doorway.admin import service
from agent_doorway.audit.bodies import CapturedBody, SqlBodyStore, show_in_session
from agent_doorway.audit.chain import verify_chain
from agent_doorway.audit.log import SqlAuditLog
from agent_doorway.db.engine import make_engine, make_sessionmaker
from agent_doorway.db.migrate import upgrade

pytestmark = [pytest.mark.integration, pytest.mark.anyio]
NOW = datetime.now(UTC)


@pytest.fixture
async def sessions(database_url: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    await upgrade(database_url)
    engine = make_engine(database_url)
    yield make_sessionmaker(engine)
    await engine.dispose()


async def tenant(sessions: async_sessionmaker[AsyncSession], slug: str) -> uuid.UUID:
    async with sessions.begin() as session:
        return (await service.create_tenant(session, slug, slug.title())).id


def body(tenant_id: uuid.UUID, task: str, captured: datetime, days: int = 30) -> CapturedBody:
    return CapturedBody(
        tenant_id=tenant_id,
        call_id=uuid.uuid4(),
        task_id=task,
        part="request",
        level="full",
        sha256="a" * 64,
        content="Refund KO-7",
        captured_at=captured,
        expires_at=captured + timedelta(days=days),
    )


async def test_save_show_purge(sessions: async_sessionmaker[AsyncSession]) -> None:
    acme, globex = await tenant(sessions, "acme"), await tenant(sessions, "globex")
    store = SqlBodyStore(sessions)
    await store.save([body(acme, "t-1", NOW), body(acme, "t-2", NOW), body(globex, "t-1", NOW)])
    async with sessions() as session:
        shown = await show_in_session(session, acme, "t-1")
    assert [b.content for b in shown] == ["Refund KO-7"]
    assert await store.purge(acme, "t-1", None) == 1
    assert await store.purge(acme, None, date(2000, 1, 1)) == 0
    async with sessions() as session:
        assert await show_in_session(session, acme, "t-2") != []
        assert await show_in_session(session, globex, "t-1") != []
    log = SqlAuditLog(sessions)
    rows = [row async for row in log.rows(acme)]
    assert [r.detail for r in rows] == [
        "task_id=t-1 before=* count=1",
        "task_id=* before=2000-01-01 count=0",
    ]
    assert verify_chain(rows, now=NOW, grace=timedelta(hours=1)).ok


async def test_purge_expired(sessions: async_sessionmaker[AsyncSession]) -> None:
    acme = await tenant(sessions, "acme")
    store = SqlBodyStore(sessions)
    await store.save([body(acme, "old", NOW - timedelta(days=2), days=1), body(acme, "new", NOW)])
    assert await store.purge_expired(NOW) == 1
    async with sessions() as session:
        assert await show_in_session(session, acme, "old") == []
        assert await show_in_session(session, acme, "new") != []
    rows = [row async for row in SqlAuditLog(sessions).rows(acme)]
    assert [r.detail for r in rows] == ["expired count=1"]
