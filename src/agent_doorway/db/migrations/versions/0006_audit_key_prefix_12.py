"""Audit rows hold admin key prefixes too (dwa_ + 8 hex = 12 characters) (phase 8).

Revision ID: 0006
Revises: 0005
"""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Widening a varchar rewrites no rows and fires no row triggers (still append-only).
    op.alter_column("audit_events", "key_prefix", type_=sa.String(12), existing_nullable=True)


def downgrade() -> None:
    op.alter_column("audit_events", "key_prefix", type_=sa.String(11), existing_nullable=True)
