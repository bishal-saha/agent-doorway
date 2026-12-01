"""Admin keys and the admin service layer against a real Postgres."""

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
