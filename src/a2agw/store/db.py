"""Engine, sessions and migrations. Pattern from MCP Gateway ``src/mcpgw/store/db.py``.

``postgresql+asyncpg://…`` in deployments, ``sqlite+aiosqlite://…`` locally and in tests.
Azure Database for PostgreSQL with Entra-only sign-in: ``A2AGW_DATABASE_ENTRA_AUTH=true``
and the URL names the Entra principal as the user (M4, ADR 0006).
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Awaitable, Callable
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

PG_ENTRA_SCOPE = "https://ossrdbms-aad.database.windows.net/.default"


def entra_password(
    azure_client_id: str | None = None, *, credential: Any = None
) -> Callable[[], Awaitable[str]]:
    """asyncpg password callable: a fresh Entra token per new connection (from MCP Gateway
    ``store/db.py``). Uses the gateway's user-assigned managed identity when
    ``azure_client_id`` is set, otherwise ``DefaultAzureCredential`` (Azure CLI sign-in on a
    developer machine). The token is never logged."""
    holder: list[Any] = [credential] if credential is not None else []

    async def password() -> str:
        import anyio

        if not holder:
            from azure.identity import DefaultAzureCredential, ManagedIdentityCredential

            holder.append(
                ManagedIdentityCredential(client_id=azure_client_id)
                if azure_client_id
                else DefaultAzureCredential(exclude_interactive_browser_credential=True)
            )
        token = await anyio.to_thread.run_sync(holder[0].get_token, PG_ENTRA_SCOPE)
        return str(token.token)

    return password


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


def make_engine(
    url: str, *, entra_auth: bool | None = None, azure_client_id: str | None = None
) -> AsyncEngine:
    """``entra_auth`` (default ``A2AGW_DATABASE_ENTRA_AUTH``) signs in with an Entra token
    instead of a password; ``azure_client_id`` (default ``A2AGW_AZURE_CLIENT_ID``) picks the
    managed identity."""
    if entra_auth is None:
        entra_auth = _truthy(os.environ.get("A2AGW_DATABASE_ENTRA_AUTH"))
    if azure_client_id is None:
        azure_client_id = os.environ.get("A2AGW_AZURE_CLIENT_ID") or None
    connect_args: dict[str, Any] = {}
    if entra_auth:
        if not url.startswith("postgresql"):
            raise ValueError("Entra database authentication needs a postgresql+asyncpg URL")
        connect_args = {"password": entra_password(azure_client_id), "ssl": "require"}
    # Tokens are checked at sign-in only; recycling keeps connections well inside a day.
    engine = create_async_engine(
        url, pool_recycle=3600, pool_pre_ping=True, connect_args=connect_args
    )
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


async def downgrade(engine: AsyncEngine, revision: str) -> None:
    """Undo migrations down to ``revision`` (``a2agw db downgrade``), before older code runs."""
    from alembic import command

    async with engine.begin() as conn:
        await conn.run_sync(lambda c: command.downgrade(_alembic_config(c), revision))


async def upgrade(engine: AsyncEngine, revision: str = "head") -> None:
    """Run Alembic migrations up to ``revision`` (``a2agw db upgrade``)."""
    async with engine.begin() as conn:
        await conn.run_sync(run_migrations, revision)
