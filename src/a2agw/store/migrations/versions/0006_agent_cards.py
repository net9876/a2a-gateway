"""Verified Agent Cards: history, verification state, manifest revision (REG-009, ADR 0014).

Nothing is fetched here. Agents registered before get a ``pending`` state on the next apply or
background round, and their card is checked then.

Revision ID: 0006
Revises: 0005
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

BIGINT = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
CARD = sa.JSON().with_variant(JSONB(), "postgresql")
TS = sa.DateTime(timezone=True)

# a2agw_append_only() comes from migration 0003.
_APPEND_ONLY = (
    """CREATE TRIGGER agent_card_snapshot_no_change BEFORE UPDATE OR DELETE ON agent_card_snapshot
  FOR EACH ROW EXECUTE FUNCTION a2agw_append_only()""",
    """CREATE TRIGGER agent_card_snapshot_no_truncate BEFORE TRUNCATE ON agent_card_snapshot
  FOR EACH STATEMENT EXECUTE FUNCTION a2agw_append_only()""",
)


def upgrade() -> None:
    op.add_column(
        "registry_agent",
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
    )
    op.create_table(
        "agent_card_snapshot",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("alias", sa.String(64), nullable=False),
        sa.Column("binding", sa.String(64), nullable=False),
        sa.Column("card_sha256", sa.String(64), nullable=False),
        sa.Column("card", CARD, nullable=False),
        sa.Column("signature_kid", sa.Text(), nullable=True),
        sa.Column("manifest_hash", sa.String(64), nullable=False),
        sa.Column("manifest_revision", sa.Integer(), nullable=False),
        sa.Column("verified_at", TS, nullable=False),
    )
    op.create_index("ix_agent_card_snapshot_alias", "agent_card_snapshot", ["alias", "id"])
    op.create_table(
        "agent_card_state",
        sa.Column("alias", sa.String(64), primary_key=True),
        sa.Column("binding", sa.String(64), nullable=False),
        sa.Column("manifest_hash", sa.String(64), nullable=False),
        sa.Column("manifest_revision", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("reason", sa.String(64), nullable=True),
        sa.Column(
            "snapshot_id", sa.Integer(), sa.ForeignKey("agent_card_snapshot.id"), nullable=True
        ),
        sa.Column("candidate", CARD, nullable=True),
        sa.Column("candidate_sha256", sa.String(64), nullable=True),
        sa.Column("changed_at", TS, nullable=False),
        sa.Column("checked_at", TS, nullable=True),
        sa.Column("verified_at", TS, nullable=True),
        sa.Column("failures", sa.Integer(), nullable=False),
        sa.Column("last_error", sa.String(64), nullable=True),
        sa.Column("retry_at", TS, nullable=True),
        sa.Column("attempt", BIGINT, nullable=False),
        sa.Column("lease_until", TS, nullable=True),
    )
    if op.get_bind().dialect.name == "postgresql":
        for statement in _APPEND_ONLY:
            op.execute(statement)


def downgrade() -> None:
    op.drop_table("agent_card_state")
    op.drop_index("ix_agent_card_snapshot_alias", table_name="agent_card_snapshot")
    op.drop_table("agent_card_snapshot")  # its triggers go with it
    op.drop_column("registry_agent", "revision")
