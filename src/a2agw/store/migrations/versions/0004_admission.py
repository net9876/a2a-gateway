"""Shared admission counters and leases (M3c: BUD-001, BUD-002, DLG-002).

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
        "admission_counter",
        sa.Column("key", sa.String(512), primary_key=True),
        sa.Column("a", sa.Float(), nullable=True),
        sa.Column("b", sa.Float(), nullable=False),
    )
    op.create_table(
        "admission_lease",
        sa.Column("counter_key", sa.String(512), primary_key=True),
        sa.Column("lease_id", sa.String(64), primary_key=True),
        sa.Column("expires_at", sa.Float(), nullable=False),
    )
    op.create_index("ix_admission_lease_lease_id", "admission_lease", ["lease_id"])


def downgrade() -> None:
    op.drop_index("ix_admission_lease_lease_id", table_name="admission_lease")
    op.drop_table("admission_lease")
    op.drop_table("admission_counter")
