"""Task and context ownership (TSK-004).

Revision ID: 0001
Revises:
Create Date: 2026-12-15
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "owned_tasks",
        sa.Column("task_id", sa.String(256), primary_key=True),
        sa.Column("alias", sa.String(64), nullable=False),
        sa.Column("owner_key", sa.String(512), nullable=False),
        sa.Column("context_id", sa.String(256), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_owned_tasks_owner", "owned_tasks", ["alias", "owner_key", "created_at"])
    op.create_table(
        "owned_contexts",
        sa.Column("context_id", sa.String(256), primary_key=True),
        sa.Column("alias", sa.String(64), nullable=False),
        sa.Column("owner_key", sa.String(512), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("owned_contexts")
    op.drop_index("ix_owned_tasks_owner", table_name="owned_tasks")
    op.drop_table("owned_tasks")
