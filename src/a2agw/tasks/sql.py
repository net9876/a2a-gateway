"""Ownership store in PostgreSQL (SQLite in tests): shared by all gateway replicas (TSK-004).

Claims are ``INSERT … ON CONFLICT DO NOTHING`` followed by a read, so two replicas racing
on the same ID agree on one owner.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from a2agw.store.db import sessionmaker, transaction
from a2agw.store.models import OwnedContext, OwnedTask, utcnow
from a2agw.tasks.ownership import Owner, TaskPage


class SqlOwnershipStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine
        self._sessions: async_sessionmaker[AsyncSession] = sessionmaker(engine)
        self._insert: Any = (
            postgresql.insert if engine.dialect.name == "postgresql" else sqlite.insert
        )

    async def task_owner(self, task_id: str) -> Owner | None:
        async with self._sessions() as s:
            row = await s.get(OwnedTask, task_id)
            return Owner(row.alias, row.owner_key) if row else None

    async def context_owner(self, context_id: str) -> Owner | None:
        async with self._sessions() as s:
            row = await s.get(OwnedContext, context_id)
            return Owner(row.alias, row.owner_key) if row else None

    async def claim_task(self, task_id: str, owner: Owner, context_id: str = "") -> bool:
        stmt = (
            self._insert(OwnedTask)
            .values(
                task_id=task_id,
                alias=owner.alias,
                owner_key=owner.owner_key,
                context_id=context_id,
                created_at=utcnow(),
            )
            .on_conflict_do_nothing(index_elements=["task_id"])
        )
        async with transaction(self._sessions) as s:
            await s.execute(stmt)
            row = await s.get(OwnedTask, task_id)
        return row is not None and Owner(row.alias, row.owner_key) == owner

    async def claim_context(self, context_id: str, owner: Owner) -> bool:
        stmt = (
            self._insert(OwnedContext)
            .values(
                context_id=context_id,
                alias=owner.alias,
                owner_key=owner.owner_key,
                created_at=utcnow(),
            )
            .on_conflict_do_nothing(index_elements=["context_id"])
        )
        async with transaction(self._sessions) as s:
            await s.execute(stmt)
            row = await s.get(OwnedContext, context_id)
        return row is not None and Owner(row.alias, row.owner_key) == owner

    async def list_tasks(
        self, owner: Owner, *, context_id: str = "", offset: int = 0, limit: int = 50
    ) -> TaskPage:
        where = [OwnedTask.alias == owner.alias, OwnedTask.owner_key == owner.owner_key]
        if context_id:
            where.append(OwnedTask.context_id == context_id)
        async with self._sessions() as s:
            total = await s.scalar(select(func.count()).select_from(OwnedTask).where(*where))
            ids = await s.scalars(
                select(OwnedTask.task_id)
                .where(*where)
                .order_by(OwnedTask.created_at.desc(), OwnedTask.task_id)
                .offset(offset)
                .limit(limit)
            )
            return TaskPage(task_ids=list(ids), total=int(total or 0))

    async def prune(self, older_than: datetime) -> int:
        async with transaction(self._sessions) as s:
            t = await s.execute(delete(OwnedTask).where(OwnedTask.created_at < older_than))
            c = await s.execute(delete(OwnedContext).where(OwnedContext.created_at < older_than))
        return int(getattr(t, "rowcount", 0) or 0) + int(getattr(c, "rowcount", 0) or 0)
