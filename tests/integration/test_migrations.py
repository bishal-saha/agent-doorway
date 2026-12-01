"""Migrations against a real Postgres (needs Docker)."""

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Connection, inspect, text

from agent_doorway.db.engine import make_engine
from agent_doorway.db.migrate import upgrade
from agent_doorway.db.models import Base

pytestmark = [pytest.mark.integration, pytest.mark.anyio]


async def test_upgrade_creates_tables(database_url: str) -> None:
    await upgrade(database_url)
    engine = make_engine(database_url)
    try:
        async with engine.connect() as conn:
            tables = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))
            version = (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar()
    finally:
        await engine.dispose()
    expected = {
        "tenants",
        "teams",
        "api_keys",
        "usage_records",
        "audit_events",
        "audit_heads",
        "captured_bodies",
    }
    assert expected <= tables
    assert version == "0006"


async def test_upgrade_is_idempotent(database_url: str) -> None:
    await upgrade(database_url)
    await upgrade(database_url)  # a second run finds nothing to do and must not fail


async def test_models_match_migrations(database_url: str) -> None:
    # If someone edits models.py but forgets a migration (or the reverse), this diff is non-empty.
    await upgrade(database_url)

    def diff(conn: Connection) -> list[object]:
        return list(compare_metadata(MigrationContext.configure(conn), Base.metadata))

    engine = make_engine(database_url)
    try:
        async with engine.connect() as conn:
            assert await conn.run_sync(diff) == []
    finally:
        await engine.dispose()


def _downgrade_sync(connection: Connection, revision: str) -> None:
    from alembic import command
    from alembic.config import Config

    from agent_doorway.db.migrate import MIGRATIONS_DIR

    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    config.attributes["connection"] = connection
    command.downgrade(config, revision)


async def test_audit_migration_down_and_up(database_url: str) -> None:
    await upgrade(database_url)
    engine = make_engine(database_url)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(_downgrade_sync, "0002")
        async with engine.connect() as conn:
            tables = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))
        assert not {"audit_events", "audit_heads", "captured_bodies", "admin_keys"} & tables
    finally:
        await engine.dispose()
    await upgrade(database_url)  # and back up again, triggers included
