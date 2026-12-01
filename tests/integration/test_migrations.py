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
    assert {"tenants", "teams", "api_keys", "usage_records"} <= tables
    assert version == "0002"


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
