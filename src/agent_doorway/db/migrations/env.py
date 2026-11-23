"""Alembic environment: always run with a connection passed in by agent_doorway.db.migrate."""

from alembic import context

from agent_doorway.db.models import Base

connection = context.config.attributes.get("connection")
if connection is None:
    raise RuntimeError("Run migrations with `doorway db upgrade`, not the alembic command.")

context.configure(connection=connection, target_metadata=Base.metadata)
with context.begin_transaction():
    context.run_migrations()
