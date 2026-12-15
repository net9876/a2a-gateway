"""Registry in the database, kill switch, admin audit (M2e: REG-007).

Revision ID: 0003
Revises: 0002
"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

BIGINT = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
TS = sa.DateTime(timezone=True)

# admin_audit is append-only on PostgreSQL, like audit_record (migration 0002).
_APPEND_ONLY = (
    """CREATE OR REPLACE FUNCTION a2agw_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION '% is append-only (%)', TG_TABLE_NAME, TG_OP;
END $$""",
    """CREATE TRIGGER admin_audit_no_change BEFORE UPDATE OR DELETE ON admin_audit
  FOR EACH ROW EXECUTE FUNCTION a2agw_append_only()""",
    """CREATE TRIGGER admin_audit_no_truncate BEFORE TRUNCATE ON admin_audit
  FOR EACH STATEMENT EXECUTE FUNCTION a2agw_append_only()""",
)


def upgrade() -> None:
    op.create_table(
        "registry_agent",
        sa.Column("alias", sa.String(64), primary_key=True),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("manifest", sa.JSON(), nullable=False),
        sa.Column("manifest_hash", sa.String(64), nullable=False),
        sa.Column("updated_at", TS, nullable=False),
    )
    op.create_table(
        "registry_caller",
        sa.Column("name", sa.String(64), primary_key=True),
        sa.Column("manifest", sa.JSON(), nullable=False),
        sa.Column("manifest_hash", sa.String(64), nullable=False),
        sa.Column("updated_at", TS, nullable=False),
    )
    op.create_table(
        "suspension",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("target", sa.String(64), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("actor", sa.String(255), nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("lifted_at", TS, nullable=True),
        sa.Column("lifted_by", sa.String(255), nullable=True),
    )
    op.create_index("ix_suspension_active", "suspension", ["kind", "target", "lifted_at"])
    op.create_table(
        "admin_audit",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("time", TS, nullable=False),
        sa.Column("actor", sa.String(255), nullable=False),
        sa.Column("action", sa.String(50), nullable=False),
        sa.Column("target", sa.String(64), nullable=False),
        sa.Column("before", sa.JSON(), nullable=True),
        sa.Column("after", sa.JSON(), nullable=True),
    )
    op.create_index("ix_admin_audit_time", "admin_audit", ["time"])
    op.create_table(
        "registry_state",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("generation", BIGINT, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
    )
    op.execute(
        "INSERT INTO registry_state (id, generation, updated_at) VALUES (1, 0, CURRENT_TIMESTAMP)"
    )
    if op.get_bind().dialect.name == "postgresql":
        for statement in _APPEND_ONLY:
            op.execute(statement)


def downgrade() -> None:
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP TRIGGER admin_audit_no_truncate ON admin_audit")
        op.execute("DROP TRIGGER admin_audit_no_change ON admin_audit")
        op.execute("DROP FUNCTION a2agw_append_only()")
    op.drop_table("registry_state")
    op.drop_index("ix_admin_audit_time", table_name="admin_audit")
    op.drop_table("admin_audit")
    op.drop_index("ix_suspension_active", table_name="suspension")
    op.drop_table("suspension")
    op.drop_table("registry_caller")
    op.drop_table("registry_agent")
