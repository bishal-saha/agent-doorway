"""Admin keys in the service layer: created, listed and revoked by the CLI only (the CLI has
database access, so it bootstraps the first one; the admin API can't mint admin keys)."""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent_doorway.admin.service import NotFound, _insert
from agent_doorway.auth.admin import generate_admin_key, looks_like_admin_key
from agent_doorway.auth.keys import hash_key
from agent_doorway.db.models import AdminKey


@dataclass(frozen=True)
class AdminPrincipal:
    id: uuid.UUID
    prefix: str
    name: str


@dataclass(frozen=True)
class CreatedAdminKey:
    id: uuid.UUID
    prefix: str
    raw: str  # shown once
    name: str


@dataclass(frozen=True)
class AdminKeyInfo:
    prefix: str
    name: str
    created_at: datetime
    revoked_at: datetime | None


class AdminAuthenticator(Protocol):
    async def authenticate(self, raw: str) -> AdminPrincipal | None: ...

    async def by_id(self, key_id: uuid.UUID) -> AdminPrincipal | None:
        """The key behind a console session, while it is not revoked."""
        ...


async def create_admin_key(session: AsyncSession, name: str) -> CreatedAdminKey:
    new = generate_admin_key()
    row = AdminKey(id=uuid.uuid4(), name=name, prefix=new.prefix, key_hash=new.key_hash)
    await _insert(session, row, "admin key")
    return CreatedAdminKey(id=row.id, prefix=new.prefix, raw=new.raw, name=name)


async def list_admin_keys(session: AsyncSession) -> list[AdminKeyInfo]:
    rows = await session.scalars(select(AdminKey).order_by(AdminKey.created_at))
    return [AdminKeyInfo(r.prefix, r.name, r.created_at, r.revoked_at) for r in rows]


async def revoke_admin_key(session: AsyncSession, prefix: str) -> None:
    key = await session.scalar(select(AdminKey).where(AdminKey.prefix == prefix))
    if key is None:
        raise NotFound(f"admin key {prefix!r} not found")
    if key.revoked_at is None:
        key.revoked_at = datetime.now(UTC)
        await session.flush()


async def admin_by_id(session: AsyncSession, key_id: uuid.UUID) -> AdminPrincipal | None:
    """The admin key behind a console session, while it is not revoked."""
    key = await session.get(AdminKey, key_id)
    if key is None or key.revoked_at is not None:
        return None
    return AdminPrincipal(key.id, key.prefix, key.name)


class SqlAdminAuthenticator:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def authenticate(self, raw: str) -> AdminPrincipal | None:
        if not looks_like_admin_key(raw):
            return None  # a tenant key, or garbage: no database round trip
        async with self._sessions() as session:
            key = await session.scalar(
                select(AdminKey).where(
                    AdminKey.key_hash == hash_key(raw), AdminKey.revoked_at.is_(None)
                )
            )
        return AdminPrincipal(key.id, key.prefix, key.name) if key is not None else None

    async def by_id(self, key_id: uuid.UUID) -> AdminPrincipal | None:
        async with self._sessions() as session:
            return await admin_by_id(session, key_id)
