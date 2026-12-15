"""Engine, sessions and migrations. Pattern from MCP Gateway ``src/mcpgw/store/db.py``.

``postgresql+asyncpg://…`` in deployments, ``sqlite+aiosqlite://…`` locally and in tests.
Entra-token sign-in to Azure PostgreSQL comes with the Azure lab (M4).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib import resources
from typing import Any

from sqlalchemy import event
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)


def make_engine(url: str) -> AsyncEngine:
    engine = create_async_engine(url, pool_recycle=3600, pool_pre_ping=True)
    if engine.dialect.name == "sqlite":

        @event.listens_for(engine.sync_engine, "connect")
        def _fk_on(dbapi_conn: Any, _record: Any) -> None:  # pyright: ignore[reportUnusedFunction]
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

    return engine


def sessionmaker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


@asynccontextmanager
async def transaction(factory: async_sessionmaker[AsyncSession]) -> AsyncIterator[AsyncSession]:
    async with factory() as session, session.begin():
        yield session


def _alembic_config(connection: Connection) -> Any:
    from alembic.config import Config

    cfg = Config()
    cfg.set_main_option(
        "script_location", str(resources.files("a2agw.store").joinpath("migrations"))
    )
    cfg.attributes["connection"] = connection
    return cfg


def run_migrations(sync_conn: Connection, revision: str = "head") -> None:
    from alembic import command

    command.upgrade(_alembic_config(sync_conn), revision)


async def upgrade(engine: AsyncEngine, revision: str = "head") -> None:
    """Run Alembic migrations up to ``revision`` (``a2agw db upgrade``)."""
    async with engine.begin() as conn:
        await conn.run_sync(run_migrations, revision)
