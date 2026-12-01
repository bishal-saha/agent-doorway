"""Admin keys and the admin service layer against a real Postgres."""

import uuid
from collections.abc import AsyncIterator

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent_doorway.admin import admin_keys
from agent_doorway.admin.service import NotFound
from agent_doorway.db.engine import make_engine, make_sessionmaker
from agent_doorway.db.migrate import upgrade

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


@pytest.fixture
async def sessions(database_url: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    await upgrade(database_url)
    engine = make_engine(database_url)
    yield make_sessionmaker(engine)
    await engine.dispose()


async def test_admin_key_create_authenticate_revoke(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with sessions.begin() as session:
        created = await admin_keys.create_admin_key(session, "ops")
    auth = admin_keys.SqlAdminAuthenticator(sessions)
    principal = await auth.authenticate(created.raw)
    assert principal is not None and principal.prefix == created.prefix
    assert await auth.authenticate("dw_0000aaaa_" + "a" * 43) is None  # a tenant key's shape
    async with sessions() as session:
        listed = await admin_keys.list_admin_keys(session)
    assert [k.prefix for k in listed] == [created.prefix]
    async with sessions.begin() as session:
        await admin_keys.revoke_admin_key(session, created.prefix)
    assert await auth.authenticate(created.raw) is None
    assert await auth.by_id(created.id) is None
    with pytest.raises(NotFound):
        async with sessions.begin() as session:
            await admin_keys.revoke_admin_key(session, "dwa_ffffffff")


async def test_key_created_and_revoked_are_audited(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    from datetime import UTC, datetime, timedelta

    from agent_doorway.admin import service
    from agent_doorway.admin.admin_keys import AdminPrincipal
    from agent_doorway.audit.chain import verify_chain
    from agent_doorway.audit.log import SqlAuditLog

    actor = AdminPrincipal(uuid.uuid4(), "dwa_0000aaaa", "ops")
    async with sessions.begin() as session:
        tenant = await service.create_tenant(session, "acme", "Acme")
        await service.create_team(session, "acme", "support")
        key = await service.create_key(session, "acme", "support", "bot", actor=actor)
    async with sessions.begin() as session:
        await service.revoke_key(session, key.prefix, actor=actor)
    rows = [row async for row in SqlAuditLog(sessions).rows(tenant.id)]
    assert [(r.event, r.key_prefix) for r in rows] == [
        ("admin.key_created", "dwa_0000aaaa"),
        ("admin.key_revoked", "dwa_0000aaaa"),
    ]
    assert key.prefix in (rows[0].detail or "") and key.raw not in repr(rows)
    assert verify_chain(rows, now=datetime.now(UTC), grace=timedelta(hours=1)).ok


async def test_admin_change_rolled_back_when_audit_fails(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_doorway.admin import service
    from agent_doorway.admin.admin_keys import AdminPrincipal
    from agent_doorway.audit.log import AuditUnavailable

    async with sessions.begin() as session:
        await service.create_tenant(session, "acme", "Acme")
        await service.create_team(session, "acme", "support")

    async def broken(*_: object, **__: object) -> None:
        raise ConnectionError("audit store gone")

    monkeypatch.setattr(service, "append_in_session", broken)
    actor = AdminPrincipal(uuid.uuid4(), "dwa_0000aaaa", "ops")
    with pytest.raises(AuditUnavailable):
        async with sessions.begin() as session:
            await service.create_key(session, "acme", "support", "bot", actor=actor)
    async with sessions() as session:
        assert await service.list_keys(session, "acme") == []  # the key was rolled back too
