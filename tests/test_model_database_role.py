"""The Model Gateway's own database role: rows only, no schema, no rewriting of history."""

from __future__ import annotations

import secrets
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from a2agw.store.db import make_engine, sessionmaker
from modelgw.store import registry as store
from modelgw.store.prepare import prepare

from .test_chat_database import AZURE, CLEAN, URL, run

ROOT = Path(__file__).parent.parent
pytestmark = [
    pytest.mark.req("MGW-011"),
    pytest.mark.skipif(not URL.startswith("postgresql"), reason="needs PostgreSQL"),
]


def engine(url: sa.URL) -> AsyncEngine:
    return make_engine(url.render_as_string(hide_password=False), entra_auth=False)


@pytest.fixture
async def lab() -> AsyncIterator[tuple[str, AsyncEngine, AsyncEngine, AsyncEngine]]:
    name, database = f"id-models-{secrets.token_hex(4)}", f"models_{secrets.token_hex(4)}"
    base = sa.make_url(URL)
    server = engine(base.set(database="postgres"))
    await run(server, *CLEAN, f'CREATE DATABASE "{database}"')
    await run(server, *AZURE)
    admin = engine(base.set(database=database))
    app = engine(base.set(database=database, username=name, password="app"))
    try:
        yield name, server, admin, app
    finally:
        await app.dispose()
        await admin.dispose()
        await run(server, f'DROP DATABASE "{database}" WITH (FORCE)')
        await run(server, f'DROP ROLE IF EXISTS "{name}"', *CLEAN)
        await server.dispose()


async def test_the_service_can_use_rows_and_nothing_else(
    lab: tuple[str, AsyncEngine, AsyncEngine, AsyncEngine],
) -> None:
    name, server, admin, app = lab
    assert await prepare(server, admin, name, "11111111-0000")
    assert not await prepare(server, admin, name, "11111111-0000")  # a second rollout
    async with sessionmaker(app)() as s, s.begin():
        await store.apply_all(s, ROOT / "model-registry", actor="test", allow_fixtures=True)
        row = await store.suspend(s, "deployment", "fixture-small", reason="test", actor="test")
        await store.lift(s, row.id, actor="test")
    for refused in (
        "CREATE TABLE more (id int)",
        "ALTER TABLE dispatch ADD COLUMN more int",
        "DROP TABLE decision",
        "UPDATE admin_audit SET actor = 'nobody'",
        "DELETE FROM admin_audit",
        "CREATE ROLE other",
    ):
        with pytest.raises(DBAPIError):
            await run(app, refused)
    with pytest.raises(ValueError, match="another identity"):
        await prepare(server, admin, name, "22222222-0000")
