"""The audit log in a real Postgres: one linear chain per tenant, even under concurrent appends,
and a table that refuses UPDATE, DELETE and TRUNCATE."""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import anyio
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent_doorway.admin import service
from agent_doorway.audit.chain import verify_chain
from agent_doorway.audit.log import AuditEntry, SqlAuditLog
from agent_doorway.db.engine import make_engine, make_sessionmaker
from agent_doorway.db.migrate import upgrade

pytestmark = [pytest.mark.integration, pytest.mark.anyio]
GRACE = timedelta(hours=1)


@pytest.fixture
async def sessions(database_url: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    await upgrade(database_url)
    engine = make_engine(database_url)
    yield make_sessionmaker(engine)
    await engine.dispose()


async def tenant(sessions: async_sessionmaker[AsyncSession], slug: str) -> uuid.UUID:
    async with sessions.begin() as session:
        created = await service.create_tenant(session, slug, slug.title())
    return created.id


async def rows(log: SqlAuditLog, tenant_id: uuid.UUID) -> list:  # type: ignore[type-arg]
    return [row async for row in log.rows(tenant_id)]


async def test_sql_append_and_verify(sessions: async_sessionmaker[AsyncSession]) -> None:
    acme = await tenant(sessions, "acme")
    log = SqlAuditLog(sessions)
    call = uuid.uuid4()
    await log.append(AuditEntry(tenant_id=acme, event="call.start", call_id=call))
    await log.append(
        AuditEntry(
            tenant_id=acme,
            event="call.end",
            call_id=call,
            input_tokens=4,
            output_tokens=7,
            cost_micros=18_000,
            fallback=False,
            rules=("pii.email", "injection.ignore"),
        )
    )
    await log.append(AuditEntry(tenant_id=acme, event="request.refused", action="block"))
    stored = await rows(log, acme)
    assert [r.seq for r in stored] == [1, 2, 3]
    assert stored[1].rules == ("pii.email", "injection.ignore")
    report = verify_chain(stored, now=datetime.now(UTC), grace=GRACE)
    assert report.ok, report.problems
    assert await log.head(acme) == (3, stored[2].row_hash)


async def test_concurrent_appends_stay_linear(sessions: async_sessionmaker[AsyncSession]) -> None:
    acme = await tenant(sessions, "acme")
    log = SqlAuditLog(sessions)
    async with anyio.create_task_group() as group:
        for _ in range(20):
            group.start_soon(log.append, AuditEntry(tenant_id=acme, event="request.refused"))
    stored = await rows(log, acme)
    assert [r.seq for r in stored] == list(range(1, 21))
    assert verify_chain(stored, now=datetime.now(UTC), grace=GRACE).ok


async def test_tenants_have_separate_chains(sessions: async_sessionmaker[AsyncSession]) -> None:
    acme, globex = await tenant(sessions, "acme"), await tenant(sessions, "globex")
    log = SqlAuditLog(sessions)
    await log.append(AuditEntry(tenant_id=acme, event="request.refused"))
    await log.append(AuditEntry(tenant_id=acme, event="request.refused"))
    row = await log.append(AuditEntry(tenant_id=globex, event="request.refused"))
    assert row.seq == 1
    assert len(await rows(log, globex)) == 1


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE audit_events SET output_tokens = 1",
        "DELETE FROM audit_events",
        "TRUNCATE audit_events",
    ],
)
async def test_update_and_delete_refused(
    sessions: async_sessionmaker[AsyncSession], statement: str
) -> None:
    acme = await tenant(sessions, "acme")
    await SqlAuditLog(sessions).append(AuditEntry(tenant_id=acme, event="request.refused"))
    with pytest.raises(DBAPIError, match="append-only"):
        async with sessions.begin() as session:
            await session.execute(text(statement))


async def test_cli_queries_and_tenants(sessions: async_sessionmaker[AsyncSession]) -> None:
    from agent_doorway.admin.service import NotFound
    from agent_doorway.audit import queries

    acme, globex = await tenant(sessions, "acme"), await tenant(sessions, "globex")
    log = SqlAuditLog(sessions)
    await log.append(AuditEntry(tenant_id=acme, event="request.refused", task_id="t-1"))
    await log.append(AuditEntry(tenant_id=acme, event="request.refused", task_id="t-2"))
    assert set(await log.tenants()) == {acme}
    async with sessions() as session:
        assert await queries.tenant_id(session, "acme") == acme
        with pytest.raises(NotFound, match="No tenant 'nope'"):
            await queries.tenant_id(session, "nope")
        everything = [row.seq async for row in queries.tenant_rows(session, acme)]
        only_t2 = [row.seq async for row in queries.tenant_rows(session, acme, "t-2")]
        assert (everything, only_t2) == ([1, 2], [2])
        assert (await queries.head(session, acme))[0] == 2
        assert await queries.head(session, globex) == (0, "0" * 64)


async def test_overlong_and_nul_values_are_stored(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    acme = await tenant(sessions, "acme")
    log = SqlAuditLog(sessions)
    await log.append(
        AuditEntry(tenant_id=acme, event="call.start", requested_model="m" * 201, tool="a\x00b")
    )
    stored = await rows(log, acme)
    assert len(stored[0].requested_model) == 200
    assert verify_chain(stored, now=datetime.now(UTC), grace=GRACE).ok


async def test_latest_rows_is_the_newest_slice(sessions: async_sessionmaker[AsyncSession]) -> None:
    from agent_doorway.audit import queries

    acme = await tenant(sessions, "acme")
    log = SqlAuditLog(sessions)
    for n in range(6):
        await log.append(AuditEntry(tenant_id=acme, event="request.refused", task_id=f"t-{n % 2}"))
    async with sessions() as session:
        newest = await queries.latest_rows(session, acme, 3)
        task = await queries.latest_rows(session, acme, 2, "t-0")
    assert [r.seq for r in newest] == [4, 5, 6]
    assert [r.seq for r in task] == [3, 5]
