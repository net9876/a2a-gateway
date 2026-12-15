"""SQLAlchemy models. Schema changes go through Alembic migrations in ``store/migrations``."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import DateTime, Index, String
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
