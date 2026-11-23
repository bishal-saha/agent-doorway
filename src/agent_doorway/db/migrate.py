"""Run Alembic migrations from code (used by `doorway db upgrade` and the tests).

There is no alembic.ini: the configuration is built here, and the migration scripts ship inside
the package, so the same command works from a checkout, a wheel or the Docker image.
"""

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import Connection

from agent_doorway.db.engine import make_engine

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def _upgrade_sync(connection: Connection, revision: str) -> None:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    # env.py picks this connection up instead of opening its own.
    config.attributes["connection"] = connection
    command.upgrade(config, revision)


async def upgrade(database_url: str, revision: str = "head") -> None:
    engine = make_engine(database_url)
    try:
        # Alembic is synchronous; run_sync hands it a sync view of the async connection.
        async with engine.begin() as conn:
            await conn.run_sync(_upgrade_sync, revision)
    finally:
        await engine.dispose()
