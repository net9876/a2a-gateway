"""Migrations of this service's own database. The engine and the Entra sign-in are shared."""

from __future__ import annotations

from importlib import resources
from typing import Any

from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine

from a2agw.store.db import make_engine
from modelgw.config import Settings


def engine_for(settings: Settings) -> AsyncEngine:
    if not settings.database_url:
        raise ValueError("set MODELGW_DATABASE_URL")
    # Both given, so that the A2A Gateway's variables are never read.
    return make_engine(
        settings.database_url,
        entra_auth=settings.database_entra_auth,
        azure_client_id=settings.azure_client_id or "",
    )


def _config(connection: Connection) -> Any:
    from alembic.config import Config

    cfg = Config()
    where = resources.files("modelgw.store").joinpath("migrations")
    cfg.set_main_option("script_location", str(where))
    cfg.attributes["connection"] = connection
    return cfg


async def upgrade(engine: AsyncEngine, revision: str = "head") -> None:
    from alembic import command

    async with engine.begin() as conn:
        await conn.run_sync(lambda c: command.upgrade(_config(c), revision))


async def downgrade(engine: AsyncEngine, revision: str) -> None:
    from alembic import command

    async with engine.begin() as conn:
        await conn.run_sync(lambda c: command.downgrade(_config(c), revision))
