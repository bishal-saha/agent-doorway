"""Admin keys and the admin service layer against a real Postgres."""

import uuid
from collections.abc import AsyncIterator
from pathlib import Path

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


async def test_budgets_blocks_and_policy_apply(
    sessions: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    from datetime import UTC, datetime
    from decimal import Decimal

    from agent_doorway.admin import policies, service, views
    from agent_doorway.admin.admin_keys import AdminPrincipal
    from agent_doorway.audit.log import AuditEntry, SqlAuditLog
    from agent_doorway.metering.spend import month_key
    from agent_doorway.metering.usage import SqlUsageRecorder, UsageEvent
    from agent_doorway.policy.store import PolicyStore

    async with sessions.begin() as session:
        tenant = await service.create_tenant(session, "acme", "Acme")
        team = await service.create_team(session, "acme", "budgeted")
        key = await service.create_key(session, "acme", "budgeted", "bot")
    (tmp_path / "acme.yaml").write_text(
        "version: 1\nteams:\n  budgeted:\n    budget:\n      monthly_usd: 0.05\n"
    )
    store = PolicyStore(tmp_path)
    principal_key = await service.SqlAuthenticator(sessions).authenticate(key.raw)
    assert principal_key is not None
    await SqlUsageRecorder(sessions).record(
        UsageEvent(
            tenant.id,
            team.id,
            principal_key.key_id,
            None,
            "mock",
            "mock",
            "mock",
            4,
            7,
            18_000,
            "v",
            "complete",
            False,
        )
    )
    log = SqlAuditLog(sessions)
    for n in range(3):
        await log.append(
            AuditEntry(
                tenant_id=tenant.id, event="request.refused", action="block", status_code=403 + n
            )
        )
    month = month_key(datetime.now(UTC))
    async with sessions() as session:
        rows = await views.budgets(session, store, "acme", month)
        blocks = await views.recent_blocks(session, "acme", 2)
    assert [(r.team, r.spent_usd, r.used_pct) for r in rows] == [("budgeted", Decimal("0.018"), 36)]
    assert [b.seq for b in blocks] == [3, 2]
    actor = AdminPrincipal(uuid.uuid4(), "dwa_0000aaaa", "ops")
    async with sessions.begin() as session:
        digest = await policies.apply_policy(
            session, tmp_path, "acme", "version: 1\n", actor, datetime.now(UTC)
        )
    assert (tmp_path / "acme.yaml").read_text() == "version: 1\n"
    last = [row async for row in log.rows(tenant.id)][-1]
    assert last.event == "admin.policy_applied" and digest in (last.detail or "")
