"""Captured bodies: prompt and response text a tenant chose to keep (phase 6b).

Revision ID: 0004
Revises: 0003
"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "captured_bodies",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.Uuid(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("call_id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.String(128), nullable=True),
        sa.Column("part", sa.String(8), nullable=False),
        sa.Column("level", sa.String(8), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_captured_bodies_tenant_task", "captured_bodies", ["tenant_id", "task_id"])
    op.create_index("ix_captured_bodies_expires", "captured_bodies", ["expires_at"])


def downgrade() -> None:
    op.drop_index("ix_captured_bodies_expires", table_name="captured_bodies")
    op.drop_index("ix_captured_bodies_tenant_task", table_name="captured_bodies")
    op.drop_table("captured_bodies")
