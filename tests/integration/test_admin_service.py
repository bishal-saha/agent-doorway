"""Admin service layer against a real Postgres (needs Docker)."""

from collections.abc import AsyncIterator

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent_doorway.admin import service
from agent_doorway.auth.keys import generate_key
from agent_doorway.db.engine import make_engine, make_sessionmaker
from agent_doorway.db.migrate import upgrade

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


@pytest.fixture
async def sessions(database_url: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    await upgrade(database_url)
    engine = make_engine(database_url)
    yield make_sessionmaker(engine)
    await engine.dispose()


async def make_key(sessions: async_sessionmaker[AsyncSession]) -> service.CreatedKey:
    async with sessions.begin() as s:
        await service.create_tenant(s, "acme", "Acme Ltd")
        await service.create_team(s, "acme", "support")
        return await service.create_key(s, "acme", "support", "support bot")


async def test_create_tenant_team_key_and_authenticate(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    created = await make_key(sessions)
    assert created.raw.startswith(created.prefix + "_")

    principal = await service.SqlAuthenticator(sessions).authenticate(created.raw)
    assert principal is not None
    assert principal.tenant_slug == "acme"
    assert principal.team_slug == "support"
    assert principal.key_prefix == created.prefix
    assert principal.key_id == created.id


async def test_duplicate_tenant_rejected(sessions: async_sessionmaker[AsyncSession]) -> None:
    async with sessions.begin() as s:
        await service.create_tenant(s, "acme", "Acme Ltd")
    with pytest.raises(service.AlreadyExists):
        async with sessions.begin() as s:
            await service.create_tenant(s, "acme", "Acme again")


async def test_unknown_tenant_not_found(sessions: async_sessionmaker[AsyncSession]) -> None:
    with pytest.raises(service.NotFound):
        async with sessions.begin() as s:
            await service.create_team(s, "nobody", "support")


async def test_list_keys_never_returns_hash_or_raw(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    created = await make_key(sessions)
    async with sessions.begin() as s:
        keys = await service.list_keys(s, "acme")
    assert [k.prefix for k in keys] == [created.prefix]
    assert keys[0].team_slug == "support"
    assert keys[0].revoked_at is None
    assert not hasattr(keys[0], "key_hash")
    assert not hasattr(keys[0], "raw")


async def test_revoked_key_rejected(sessions: async_sessionmaker[AsyncSession]) -> None:
    created = await make_key(sessions)
    async with sessions.begin() as s:
        await service.revoke_key(s, created.prefix)
    assert await service.SqlAuthenticator(sessions).authenticate(created.raw) is None
    async with sessions.begin() as s:
        keys = await service.list_keys(s, "acme")
    assert keys[0].revoked_at is not None


async def test_revoke_unknown_prefix_not_found(sessions: async_sessionmaker[AsyncSession]) -> None:
    with pytest.raises(service.NotFound):
        async with sessions.begin() as s:
            await service.revoke_key(s, "dw_00000000")


async def test_malformed_key_rejected(sessions: async_sessionmaker[AsyncSession]) -> None:
    await make_key(sessions)
    auth = service.SqlAuthenticator(sessions)
    assert await auth.authenticate("") is None
    assert await auth.authenticate("not-a-key") is None


async def test_unknown_key_rejected(sessions: async_sessionmaker[AsyncSession]) -> None:
    await make_key(sessions)
    # Well-formed but never issued.
    assert await service.SqlAuthenticator(sessions).authenticate(generate_key().raw) is None


@pytest.mark.parametrize("slug", ["", "a", "Acme", "acme_ltd", "-acme", "a" * 41])
async def test_invalid_slug_rejected(slug: str) -> None:
    with pytest.raises(ValueError, match="slug"):
        service.validate_slug(slug)
