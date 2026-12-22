"""SQLAlchemy models. Schema changes go through Alembic migrations in ``store/migrations``."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, BigInteger, DateTime, Float, Index, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(UTC)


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
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RegistryCaller(Base):
    __tablename__ = "registry_caller"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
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
