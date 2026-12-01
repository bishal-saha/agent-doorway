"""Tenants, teams and API keys.

Every function takes an open session and only flushes: the caller owns the transaction
(``async with sessions.begin() as session: ...``), so several calls commit or roll back together.
"""

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent_doorway.audit.log import AuditEntry, AuditUnavailable, append_in_session
from agent_doorway.auth.keys import generate_key, hash_key, looks_like_key
from agent_doorway.auth.principal import Principal
from agent_doorway.db.models import ApiKey, Base, Team, Tenant

if TYPE_CHECKING:
    from agent_doorway.admin.admin_keys import AdminPrincipal

SLUG_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]{1,38}")


class AdminError(Exception):
    """A request the admin service refuses; the message is safe to show to the operator."""


class NotFound(AdminError):
    pass


class AlreadyExists(AdminError):
    pass


class StorageError(AdminError):
    """A file the gateway needs could not be read or written (HTTP 503)."""


class Conflict(AdminError):
    """The request is fine, but the gateway is not set up for it (HTTP 409)."""


@dataclass(frozen=True)
class TenantInfo:
    id: uuid.UUID
    slug: str
    name: str


@dataclass(frozen=True)
class TeamInfo:
    id: uuid.UUID
    tenant_slug: str
    slug: str


@dataclass(frozen=True)
class CreatedKey:
    id: uuid.UUID
    prefix: str
    raw: str  # the only time the raw key exists outside the caller's hands
    tenant_slug: str
    team_slug: str


@dataclass(frozen=True)
class KeyInfo:
    prefix: str
    name: str
    team_slug: str
    created_at: datetime
    revoked_at: datetime | None


def validate_slug(slug: str) -> str:
    if not SLUG_PATTERN.fullmatch(slug):
        raise ValueError(
            f"invalid slug {slug!r}: use 2-39 lowercase letters, digits or hyphens, "
            "starting with a letter or digit"
        )
    return slug


async def _insert(session: AsyncSession, row: Base, what: str) -> None:
    # A savepoint, so a duplicate only undoes this insert, not the caller's whole transaction.
    try:
        async with session.begin_nested():
            session.add(row)
    except IntegrityError:
        raise AlreadyExists(f"{what} already exists") from None


async def _tenant(session: AsyncSession, slug: str) -> Tenant:
    tenant = await session.scalar(select(Tenant).where(Tenant.slug == slug))
    if tenant is None:
        raise NotFound(f"tenant {slug!r} not found")
    return tenant


async def _team(session: AsyncSession, tenant: Tenant, slug: str) -> Team:
    team = await session.scalar(select(Team).where(Team.tenant_id == tenant.id, Team.slug == slug))
    if team is None:
        raise NotFound(f"team {slug!r} not found in tenant {tenant.slug!r}")
    return team


async def create_tenant(session: AsyncSession, slug: str, name: str) -> TenantInfo:
    tenant = Tenant(slug=validate_slug(slug), name=name)
    await _insert(session, tenant, f"tenant {slug!r}")
    return TenantInfo(id=tenant.id, slug=tenant.slug, name=tenant.name)


async def create_team(session: AsyncSession, tenant_slug: str, slug: str) -> TeamInfo:
    tenant = await _tenant(session, tenant_slug)
    team = Team(tenant_id=tenant.id, slug=validate_slug(slug))
    await _insert(session, team, f"team {slug!r} in tenant {tenant_slug!r}")
    return TeamInfo(id=team.id, tenant_slug=tenant.slug, slug=team.slug)


async def list_tenants(session: AsyncSession) -> list[TenantInfo]:
    rows = await session.scalars(select(Tenant).order_by(Tenant.slug))
    return [TenantInfo(id=t.id, slug=t.slug, name=t.name) for t in rows]


async def list_teams(session: AsyncSession, tenant_slug: str) -> list[TeamInfo]:
    tenant = await _tenant(session, tenant_slug)
    rows = await session.scalars(
        select(Team).where(Team.tenant_id == tenant.id).order_by(Team.slug)
    )
    return [TeamInfo(id=t.id, tenant_slug=tenant.slug, slug=t.slug) for t in rows]


async def _audit_admin(
    session: AsyncSession, tenant_id: uuid.UUID, event: str, actor: "AdminPrincipal", detail: str
) -> None:
    """An admin change, in the tenant's chain, in the same transaction as the change: if the row
    can't be written the whole change rolls back (fail closed, ADR 0011)."""
    entry = AuditEntry(tenant_id=tenant_id, event=event, key_prefix=actor.prefix, detail=detail)
    try:
        await append_in_session(session, entry, datetime.now(UTC))
    except Exception as error:
        raise AuditUnavailable(type(error).__name__) from error


async def create_key(
    session: AsyncSession,
    tenant_slug: str,
    team_slug: str,
    name: str,
    actor: "AdminPrincipal | None" = None,
) -> CreatedKey:
    tenant = await _tenant(session, tenant_slug)
    team = await _team(session, tenant, team_slug)
    new = generate_key()
    row = ApiKey(
        tenant_id=tenant.id,
        team_id=team.id,
        name=name,
        prefix=new.prefix,
        key_hash=new.key_hash,
    )
    await _insert(session, row, "key")  # a prefix collision is astronomically unlikely
    if actor is not None:
        detail = f"key {new.prefix} team {team.slug}"
        await _audit_admin(session, tenant.id, "admin.key_created", actor, detail)
    return CreatedKey(
        id=row.id, prefix=new.prefix, raw=new.raw, tenant_slug=tenant.slug, team_slug=team.slug
    )


async def list_keys(session: AsyncSession, tenant_slug: str) -> list[KeyInfo]:
    tenant = await _tenant(session, tenant_slug)
    rows = await session.execute(
        select(ApiKey, Team.slug)
        .join(Team, ApiKey.team_id == Team.id)
        .where(ApiKey.tenant_id == tenant.id)
        .order_by(ApiKey.created_at)
    )
    return [
        KeyInfo(
            prefix=key.prefix,
            name=key.name,
            team_slug=team_slug,
            created_at=key.created_at,
            revoked_at=key.revoked_at,
        )
        for key, team_slug in rows
    ]


async def revoke_key(
    session: AsyncSession, prefix: str, actor: "AdminPrincipal | None" = None
) -> None:
    key = await session.scalar(select(ApiKey).where(ApiKey.prefix == prefix))
    if key is None:
        raise NotFound(f"key {prefix!r} not found")
    if key.revoked_at is None:
        key.revoked_at = datetime.now(UTC)
        await session.flush()
        if actor is not None:
            await _audit_admin(session, key.tenant_id, "admin.key_revoked", actor, f"key {prefix}")


class SqlAuthenticator:
    """Resolves a raw key to its principal with one indexed lookup on the key's hash."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def authenticate(self, raw_key: str) -> Principal | None:
        if not looks_like_key(raw_key):
            return None  # don't spend a database round trip on garbage
        async with self._sessions() as session:
            row = (
                await session.execute(
                    select(ApiKey, Tenant.slug, Team.slug)
                    .join(Tenant, ApiKey.tenant_id == Tenant.id)
                    .join(Team, ApiKey.team_id == Team.id)
                    .where(ApiKey.key_hash == hash_key(raw_key), ApiKey.revoked_at.is_(None))
                )
            ).first()
        if row is None:
            return None
        key, tenant_slug, team_slug = row
        return Principal(
            tenant_id=key.tenant_id,
            tenant_slug=tenant_slug,
            team_id=key.team_id,
            team_slug=team_slug,
            key_id=key.id,
            key_prefix=key.prefix,
        )
