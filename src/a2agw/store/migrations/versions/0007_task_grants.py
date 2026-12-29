"""Task policies and the grant tree (ADR 0016).

Only adds tables: older code runs on this schema. The downgrade also removes what older code
cannot read, the manifests that use the new fields; they come back with the next apply.

Revision ID: 0007
Revises: 0006
"""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

TS = sa.DateTime(timezone=True)


def _text(name: str, size: int, **kw: object) -> sa.Column:
    return sa.Column(name, sa.String(size), nullable=False, **kw)  # type: ignore[arg-type]


def upgrade() -> None:
    op.create_table(
        "registry_task",
        _text("task", 64, primary_key=True),
        sa.Column("manifest", sa.JSON(), nullable=False),
        _text("manifest_hash", 64),
        sa.Column("updated_at", TS, nullable=False),
    )
    op.create_table(
        "task_root",
        _text("id", 32, primary_key=True),
        _text("tenant_id", 64),
        _text("user_id", 64),
        _text("origin", 64),
        _text("request_key", 64),
        _text("request_hash", 64),
        _text("task", 64),
        sa.Column("policy_version", sa.Integer(), nullable=False),
        _text("policy_hash", 64),
        _text("resource_type", 40),
        _text("resource_id", 200),
        sa.Column("agent_calls", sa.Integer(), nullable=False),
        sa.Column("tool_calls", sa.Integer(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("expires_at", sa.Float(), nullable=False),
    )
    op.create_index(
        "uq_task_root_request",
        "task_root",
        ["tenant_id", "user_id", "origin", "request_key"],
        unique=True,
    )
    op.create_index("ix_task_root_expires", "task_root", ["expires_at"])
    op.create_table(
        "task_grant",
        _text("id", 32, primary_key=True),
        sa.Column(
            "root_id",
            sa.String(32),
            sa.ForeignKey("task_root.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "parent_id",
            sa.String(32),
            sa.ForeignKey("task_grant.id", ondelete="CASCADE"),
            nullable=True,
        ),
        _text("kind", 8),
        _text("holder", 64),
        sa.Column("path", sa.JSON(), nullable=False),
        sa.Column("permissions", sa.JSON(), nullable=False),
        sa.Column("tools", sa.JSON(), nullable=False),
        _text("status", 10),
        _text("message_key", 64),
        _text("message_hash", 64),
        sa.Column("uses", sa.Integer(), nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("expires_at", sa.Float(), nullable=False),
        sa.Column("revoked_at", TS, nullable=True),
        sa.Column("revoked_by", sa.String(255), nullable=True),
        sa.Column("revoked_reason", sa.Text(), nullable=True),
    )
    op.create_index(
        "uq_task_grant_message",
        "task_grant",
        ["parent_id", "kind", "holder", "message_key"],
        unique=True,
    )
    op.create_index("ix_task_grant_root", "task_grant", ["root_id"])
    op.create_table(
        "task_grant_call",
        sa.Column(
            "grant_id",
            sa.String(32),
            sa.ForeignKey("task_grant.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        _text("call_key", 64, primary_key=True),
        _text("tool", 200),
        _text("arguments_hash", 64),
        sa.Column("uses", sa.Integer(), nullable=False),
    )
    op.create_table(
        "task_grant_task",
        _text("task_id", 256, primary_key=True),
        _text("alias", 64),
        sa.Column(
            "grant_id",
            sa.String(32),
            sa.ForeignKey("task_grant.id", ondelete="CASCADE"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    db = op.get_bind()
    agent = sa.table("registry_agent", sa.column("alias"), sa.column("manifest", sa.JSON()))
    caller = sa.table("registry_caller", sa.column("name"), sa.column("manifest", sa.JSON()))
    gone: set[str] = set()
    for name, doc in db.execute(sa.select(caller.c.name, caller.c.manifest)).all():
        if doc.get("agent") and doc.get("on_behalf_of"):
            gone.add(name)
            db.execute(sa.delete(caller).where(caller.c.name == name))
    for alias, doc in db.execute(sa.select(agent.c.alias, agent.c.manifest)).all():
        if "requires_grant" in doc:
            db.execute(sa.delete(agent).where(agent.c.alias == alias))
        elif gone & set(doc.get("allowed_callers", [])):
            kept = [c for c in doc["allowed_callers"] if c not in gone]
            db.execute(
                sa.update(agent)
                .where(agent.c.alias == alias)
                .values(manifest={**doc, "allowed_callers": kept})
            )
    for table in ("task_grant_task", "task_grant_call", "task_grant", "task_root"):
        op.drop_table(table)
    op.drop_table("registry_task")
