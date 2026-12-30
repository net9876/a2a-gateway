"""Conversations in a database: PostgreSQL in deployments, SQLite locally and in tests.

Every statement names the owner, so an ID alone never finds a row. A writer names the version it
read; a different version in the table is a ``Conflict``. The document is the caller's: this module
does not look into it and never logs it.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError, IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

metadata = sa.MetaData()
conversations = sa.Table(
    "agent_conversations",
    metadata,
    sa.Column("tenant", sa.String(64), primary_key=True),
    sa.Column("owner", sa.String(64), primary_key=True),
    sa.Column("id", sa.String(64), primary_key=True),
    sa.Column("version", sa.Integer, nullable=False),
    sa.Column("last_write", sa.String(64), nullable=False),
    sa.Column("state", sa.JSON, nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False, index=True),
)
PG_ENTRA_SCOPE = "https://ossrdbms-aad.database.windows.net/.default"


class Conflict(Exception):
    """Someone else changed or deleted the conversation."""


class Unavailable(Exception):
    """The database did not answer. Names the error type only."""


@dataclass(frozen=True, slots=True)
class Owner:
    tenant: str
    user: str


@dataclass(frozen=True, slots=True)
class Saved:
    id: str
    version: int
    state: dict[str, Any] = field(repr=False)


def _entra_password(client_id: str | None) -> Callable[[], Awaitable[str]]:
    """A fresh Entra token for each new connection, as in ``a2agw.store.db``."""
    holder: list[Any] = []

    async def password() -> str:
        import asyncio

        if not holder:
            from azure.identity import DefaultAzureCredential, ManagedIdentityCredential

            holder.append(
                ManagedIdentityCredential(client_id=client_id)
                if client_id
                else DefaultAzureCredential()
            )
        token = await asyncio.to_thread(holder[0].get_token, PG_ENTRA_SCOPE)
        return str(token.token)

    return password


def make_engine(url: str, env: Mapping[str, str] | None = None) -> AsyncEngine:
    """``AGENT_STATE_ENTRA_AUTH=1`` signs in to PostgreSQL with the app's identity."""
    env = os.environ if env is None else env
    args: dict[str, Any] = {}
    if env.get("AGENT_STATE_ENTRA_AUTH") == "1":
        if not url.startswith("postgresql"):
            raise ValueError("AGENT_STATE_ENTRA_AUTH needs a postgresql+asyncpg URL")
        args = {"password": _entra_password(env.get("AZURE_CLIENT_ID")), "ssl": "require"}
    return create_async_engine(url, pool_recycle=3600, pool_pre_ping=True, connect_args=args)


async def upgrade(engine: AsyncEngine, revision: str = "head") -> None:
    from alembic import command
    from alembic.config import Config

    def run(connection: sa.Connection) -> None:
        config = Config()
        config.set_main_option("script_location", str(Path(__file__).parent / "migrations"))
        config.attributes["connection"] = connection
        (command.downgrade if revision == "base" else command.upgrade)(config, revision)

    async with engine.begin() as connection:
        await connection.run_sync(run)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)  # SQLite forgets the zone


class ConversationStore:
    def __init__(
        self,
        engine: AsyncEngine,
        retention: timedelta,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._engine = engine
        self._retention = retention
        self._clock = clock

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[AsyncConnection]:
        try:
            async with self._engine.begin() as connection:
                yield connection
        except IntegrityError:
            raise Conflict from None
        except (DBAPIError, SQLAlchemyError, OSError, TimeoutError) as exc:
            raise Unavailable(type(exc).__name__) from None

    @staticmethod
    def _mine(owner: Owner) -> sa.ColumnElement[bool]:
        c = conversations.c
        return sa.and_(c.tenant == owner.tenant, c.owner == owner.user)

    async def load(self, owner: Owner, limit: int) -> list[Saved]:
        """The newest ones, oldest first. Expired rows of all owners are deleted on the way."""
        c, now = conversations.c, self._clock()
        async with self._transaction() as db:
            await db.execute(sa.delete(conversations).where(c.expires_at <= now))
            rows = await db.execute(
                sa.select(c.id, c.version, c.state)
                .where(self._mine(owner))
                .order_by(c.updated_at.desc(), c.id)
                .limit(limit)
            )
            return [Saved(r.id, r.version, r.state) for r in reversed(rows.all())]

    async def get(self, owner: Owner, id: str) -> Saved | None:
        c = conversations.c
        async with self._transaction() as db:
            row = (
                await db.execute(
                    sa.select(c.version, c.state, c.expires_at).where(self._mine(owner), c.id == id)
                )
            ).one_or_none()
        if row is None or _aware(row.expires_at) <= self._clock():
            return None
        return Saved(id, row.version, row.state)

    async def save(
        self,
        owner: Owner,
        id: str,
        state: Mapping[str, Any],
        *,
        version: int,
        write: str,
        unsure: str = "",
    ) -> int:
        """Returns the new version. ``version`` is 0 for a new conversation. ``write`` names this
        write: repeating it changes nothing. ``unsure`` names an earlier write of the same writer
        that ended in ``Unavailable`` and may have been stored after all."""
        c, now = conversations.c, self._clock()
        values = {
            "last_write": write,
            "state": dict(state),
            "updated_at": now,
            "expires_at": now + self._retention,
        }
        async with self._transaction() as db:
            row = (
                await db.execute(
                    sa.select(c.version, c.last_write).where(self._mine(owner), c.id == id)
                )
            ).one_or_none()
            if row is None:
                if version:
                    raise Conflict
                key = {"tenant": owner.tenant, "owner": owner.user, "id": id}
                await db.execute(sa.insert(conversations).values(**key, version=1, **values))
                return 1
            if row.last_write == write:
                return row.version
            if row.version != version and not (unsure and row.last_write == unsure):
                raise Conflict
            done = await db.execute(
                sa.update(conversations)
                .where(self._mine(owner), c.id == id, c.version == row.version)
                .values(version=row.version + 1, **values)
            )
            if done.rowcount != 1:  # another writer was faster
                raise Conflict
            return row.version + 1

    async def delete(self, owner: Owner, id: str) -> None:
        async with self._transaction() as db:
            await db.execute(
                sa.delete(conversations).where(self._mine(owner), conversations.c.id == id)
            )
