"""Keys of requests that were sent to a provider (MGW-023).

Revision ID: 0002
Revises: 0001
"""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "dispatch",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_dispatch_created_at", "dispatch", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_dispatch_created_at", table_name="dispatch")
    op.drop_table("dispatch")
