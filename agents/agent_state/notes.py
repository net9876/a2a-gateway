"""Long-term notes of a user, apart from conversations. What may be a note is the caller's rule;
this module keeps owner, source, date, sensitivity and expiry with it."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine

from agent_state.store import Owner, aware, metadata, transaction

notes = sa.Table(
    "agent_notes",
    metadata,
    sa.Column("tenant", sa.String(64), primary_key=True),
    sa.Column("owner", sa.String(64), primary_key=True),
    sa.Column("id", sa.String(64), primary_key=True),
    sa.Column("text", sa.Text, nullable=False),
    sa.Column("source", sa.String(32), nullable=False),
    sa.Column("sensitivity", sa.String(16), nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False, index=True),
)


class Full(Exception):
    """The user has as many notes as allowed."""


@dataclass(frozen=True, slots=True)
class Note:
    id: str
    text: str = field(repr=False)
    source: str
    sensitivity: str
    created: datetime
    expires: datetime


class NoteStore:
    def __init__(
        self,
        engine: AsyncEngine,
        retention: timedelta,
        limit: int,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._engine = engine
        self._retention = retention
        self._limit = limit
        self._clock = clock

    @staticmethod
    def _mine(owner: Owner) -> sa.ColumnElement[bool]:
        return sa.and_(notes.c.tenant == owner.tenant, notes.c.owner == owner.user)

    async def list(self, owner: Owner) -> list[Note]:
        """Oldest first. Expired notes of all owners are deleted on the way."""
        c = notes.c
        async with transaction(self._engine) as db:
            await db.execute(sa.delete(notes).where(c.expires_at <= self._clock()))
            rows = await db.execute(
                sa.select(notes).where(self._mine(owner)).order_by(c.created_at, c.id)
            )
            return [
                Note(
                    r.id, r.text, r.source, r.sensitivity, aware(r.created_at), aware(r.expires_at)
                )
                for r in rows
            ]

    async def add(self, owner: Owner, id: str, text: str, *, source: str, sensitivity: str) -> None:
        """Adding the same ID again changes nothing. Raises ``Full``."""
        c, now = notes.c, self._clock()
        async with transaction(self._engine) as db:
            mine = (
                await db.execute(
                    sa.select(c.id).where(self._mine(owner), c.expires_at > now).with_for_update()
                )
            ).scalars()
            ids = set(mine)
            if id in ids:
                return
            if len(ids) >= self._limit:
                raise Full
            await db.execute(
                sa.insert(notes).values(
                    tenant=owner.tenant,
                    owner=owner.user,
                    id=id,
                    text=text,
                    source=source,
                    sensitivity=sensitivity,
                    created_at=now,
                    expires_at=now + self._retention,
                )
            )

    async def delete(self, owner: Owner, id: str) -> None:
        async with transaction(self._engine) as db:
            await db.execute(sa.delete(notes).where(self._mine(owner), notes.c.id == id))
