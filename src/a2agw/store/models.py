"""SQLAlchemy models. Schema changes go through Alembic migrations in ``store/migrations``."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(UTC)


CARD_JSON = JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql")


class Base(DeclarativeBase):
    pass


class OwnedTask(Base):
    """A task the gateway has seen, bound to its agent alias and owner (TSK-001)."""

    __tablename__ = "owned_tasks"

    task_id: Mapped[str] = mapped_column(String(256), primary_key=True)
    alias: Mapped[str] = mapped_column(String(64))
    owner_key: Mapped[str] = mapped_column(String(512))
    context_id: Mapped[str] = mapped_column(String(256), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (Index("ix_owned_tasks_owner", "alias", "owner_key", "created_at"),)


class OwnedContext(Base):
    __tablename__ = "owned_contexts"

    context_id: Mapped[str] = mapped_column(String(256), primary_key=True)
    alias: Mapped[str] = mapped_column(String(64))
    owner_key: Mapped[str] = mapped_column(String(512))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AuditRecord(Base):
    """The audit hash chain (AUD-002). ``line`` is the exact JSON line the replica logged;
    ``hash`` = SHA-256(previous hash + "\\n" + line). ``seq`` has no gaps: writers append
    under the lock on ``audit_chain_head``. On PostgreSQL a trigger refuses UPDATE, DELETE
    and TRUNCATE (migration 0002)."""

    __tablename__ = "audit_record"

    seq: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer(), "sqlite"), primary_key=True, autoincrement=False
    )
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True
    )
    instance: Mapped[str] = mapped_column(String(128))
    line: Mapped[str] = mapped_column(Text)
    hash: Mapped[str] = mapped_column(String(64))


class AuditChainHead(Base):
    """Single row (id 1): the last ``seq`` and ``hash``. Locked while a batch is appended."""

    __tablename__ = "audit_chain_head"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    seq: Mapped[int] = mapped_column(BigInteger().with_variant(Integer(), "sqlite"), default=0)
    hash: Mapped[str] = mapped_column(String(64))


class RegistryAgent(Base):
    """An agent manifest as last applied from Git (REG-007). Removing the manifest retires
    the agent; the row and its history stay."""

    __tablename__ = "registry_agent"

    alias: Mapped[str] = mapped_column(String(64), primary_key=True)
    state: Mapped[str] = mapped_column(String(16))
    manifest: Mapped[dict[str, Any]] = mapped_column(JSON)
    manifest_hash: Mapped[str] = mapped_column(String(64))
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    """Counts the changes of this manifest (REG-009)."""
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AgentCardSnapshot(Base):
    """A card that passed every check, as the agent served it (REG-009). One row per approved
    card version; rows are never changed (trigger on PostgreSQL, migration 0006)."""

    __tablename__ = "agent_card_snapshot"
    __table_args__ = (Index("ix_agent_card_snapshot_alias", "alias", "id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    alias: Mapped[str] = mapped_column(String(64))
    binding: Mapped[str] = mapped_column(String(64))
    card_sha256: Mapped[str] = mapped_column(String(64))
    card: Mapped[dict[str, Any]] = mapped_column(CARD_JSON)
    signature_kid: Mapped[str | None] = mapped_column(Text, default=None)
    manifest_hash: Mapped[str] = mapped_column(String(64))
    manifest_revision: Mapped[int] = mapped_column(Integer)
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AgentCardState(Base):
    """Verification state of each agent's card (REG-009): ``pending``, ``verified`` or
    ``blocked``. ``binding`` ties it to the approved manifest (``registry/verify.py``)."""

    __tablename__ = "agent_card_state"

    alias: Mapped[str] = mapped_column(String(64), primary_key=True)
    binding: Mapped[str] = mapped_column(String(64))
    manifest_hash: Mapped[str] = mapped_column(String(64))
    manifest_revision: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str | None] = mapped_column(String(64), default=None)
    snapshot_id: Mapped[int | None] = mapped_column(
        ForeignKey("agent_card_snapshot.id"), default=None
    )
    """The verified card for ``binding``; kept while the agent is blocked."""
    candidate: Mapped[dict[str, Any] | None] = mapped_column(CARD_JSON, default=None)
    """What a blocked agent serves instead, for review. Never served or used."""
    candidate_sha256: Mapped[str | None] = mapped_column(String(64), default=None)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    """Last check that got an answer from the agent or tried to."""
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    """Last check the card passed."""
    failures: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(String(64), default=None)
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    """Next check when not on the regular schedule: pending, blocked or unreachable."""
    attempt: Mapped[int] = mapped_column(BigInteger().with_variant(Integer(), "sqlite"), default=0)
    """Fencing token: only the check that was started last may write its result."""
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    """A replica is checking until then."""


class RegistryCaller(Base):
    __tablename__ = "registry_caller"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    manifest: Mapped[dict[str, Any]] = mapped_column(JSON)
    manifest_hash: Mapped[str] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RegistryTask(Base):
    """A task policy as last applied from Git (ADR 0016)."""

    __tablename__ = "registry_task"

    task: Mapped[str] = mapped_column(String(64), primary_key=True)
    manifest: Mapped[dict[str, Any]] = mapped_column(JSON)
    manifest_hash: Mapped[str] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Suspension(Base):
    """Kill switch entries (REG-007): ``kind`` is ``agent`` (an alias) or ``caller``."""

    __tablename__ = "suspension"
    __table_args__ = (Index("ix_suspension_active", "kind", "target", "lifted_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(10))
    target: Mapped[str] = mapped_column(String(64))
    reason: Mapped[str] = mapped_column(Text)
    actor: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    lifted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    lifted_by: Mapped[str | None] = mapped_column(String(255), default=None)


class AdminAudit(Base):
    """Every registry change and kill-switch action, with before and after state. Append-only
    on PostgreSQL (migration 0003)."""

    __tablename__ = "admin_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    time: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    actor: Mapped[str] = mapped_column(String(255))
    action: Mapped[str] = mapped_column(String(50))
    target: Mapped[str] = mapped_column(String(64))
    before: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)


class RegistryState(Base):
    """Single row (id 1). ``generation`` increases with every change; replicas poll it.
    ``release`` is the newest registry release applied at start-up (ADR 0008)."""

    __tablename__ = "registry_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    generation: Mapped[int] = mapped_column(BigInteger().with_variant(Integer(), "sqlite"))
    release: Mapped[int] = mapped_column(BigInteger(), default=0, server_default="0")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AdmissionCounter(Base):
    """Shared rate and budget counters (BUD-001; MCP Gateway ADR 0011). ``key`` names the
    counter, e.g. ``r|caller/agent:client-a|120/min``; ``a``/``b`` are its state (see
    ``dataplane/admission.py``). One row per counter, not per window."""

    __tablename__ = "admission_counter"

    key: Mapped[str] = mapped_column(String(512), primary_key=True)
    a: Mapped[float | None] = mapped_column(Float, nullable=True)
    b: Mapped[float] = mapped_column(Float, default=0.0)


class AdmissionLease(Base):
    """A call in flight under a concurrency limit. One row per (counter, lease);
    ``expires_at`` (epoch seconds) frees the slot if a replica dies."""

    __tablename__ = "admission_lease"

    counter_key: Mapped[str] = mapped_column(String(512), primary_key=True)
    lease_id: Mapped[str] = mapped_column(String(64), primary_key=True, index=True)
    expires_at: Mapped[float] = mapped_column(Float, nullable=False)


class TaskRoot(Base):
    """One authorized task of one user: the request record and the root of a grant tree (ADR
    0016). Its row lock serialises everything that changes the tree or spends its budget."""

    __tablename__ = "task_root"
    __table_args__ = (
        Index("uq_task_root_request", "tenant_id", "user_id", "origin", "request_key", unique=True),
        Index("ix_task_root_expires", "expires_at"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64))
    user_id: Mapped[str] = mapped_column(String(64))
    origin: Mapped[str] = mapped_column(String(64))
    """Caller name of the application the user asked through."""
    request_key: Mapped[str] = mapped_column(String(64))
    request_hash: Mapped[str] = mapped_column(String(64))
    """SHA-256 of the whole request, its random key included. The text itself is not kept."""
    task: Mapped[str] = mapped_column(String(64))
    policy_version: Mapped[int] = mapped_column(Integer)
    policy_hash: Mapped[str] = mapped_column(String(64))
    resource_type: Mapped[str] = mapped_column(String(40))
    resource_id: Mapped[str] = mapped_column(String(200))
    agent_calls: Mapped[int] = mapped_column(Integer, default=0)
    tool_calls: Mapped[int] = mapped_column(Integer, default=0)
    """Spent so far, by all branches together."""
    revision: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[float] = mapped_column(Float)


class TaskGrant(Base):
    """One node of the tree. ``root`` and ``a2a`` grants are for calls through this gateway,
    ``mcp`` grants for tools at the MCP gateway. Only the status ever changes."""

    __tablename__ = "task_grant"
    __table_args__ = (
        Index("uq_task_grant_message", "parent_id", "kind", "holder", "message_key", unique=True),
        Index("ix_task_grant_root", "root_id"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    root_id: Mapped[str] = mapped_column(ForeignKey("task_root.id", ondelete="CASCADE"))
    parent_id: Mapped[str | None] = mapped_column(
        ForeignKey("task_grant.id", ondelete="CASCADE"), default=None
    )
    kind: Mapped[str] = mapped_column(String(8))
    holder: Mapped[str] = mapped_column(String(64))
    """Caller name for the root, agent alias below it."""
    path: Mapped[list[str]] = mapped_column(JSON)
    permissions: Mapped[list[str]] = mapped_column(JSON)
    tools: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(10), default="active")
    message_key: Mapped[str] = mapped_column(String(64), default="")
    message_hash: Mapped[str] = mapped_column(String(64), default="")
    uses: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[float] = mapped_column(Float)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    revoked_by: Mapped[str | None] = mapped_column(String(255), default=None)
    revoked_reason: Mapped[str | None] = mapped_column(Text, default=None)


class TaskGrantCall(Base):
    """A tool call admitted under an ``mcp`` grant; the key makes a retry the same call."""

    __tablename__ = "task_grant_call"

    grant_id: Mapped[str] = mapped_column(
        ForeignKey("task_grant.id", ondelete="CASCADE"), primary_key=True
    )
    call_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    tool: Mapped[str] = mapped_column(String(200))
    arguments_hash: Mapped[str] = mapped_column(String(64))
    uses: Mapped[int] = mapped_column(Integer, default=1)


class TaskGrantTask(Base):
    """The A2A task an agent opened under a grant: follow-ups need the same grant."""

    __tablename__ = "task_grant_task"

    task_id: Mapped[str] = mapped_column(String(256), primary_key=True)
    alias: Mapped[str] = mapped_column(String(64))
    grant_id: Mapped[str] = mapped_column(ForeignKey("task_grant.id", ondelete="CASCADE"))
    """The caller's grant, not the one issued to the agent."""
