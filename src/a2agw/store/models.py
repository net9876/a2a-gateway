"""SQLAlchemy models. Schema changes go through Alembic migrations in ``store/migrations``."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import BigInteger, DateTime, Index, Integer, String, Text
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
