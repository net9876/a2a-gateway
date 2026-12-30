"""The chat's own database role: rows only, no schema, no other database (CTX-005)."""

from __future__ import annotations

import os
import secrets
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from . import test_chat_orchestrator as _path  # noqa: F401  (puts agents/ on the path)

from agent_state import ConversationStore, NoteStore, Owner, make_engine  # isort: skip
from agent_state.prepare import prepare  # isort: skip

URL = os.environ.get("A2AGW_TEST_DATABASE_URL", "")
pytestmark = [
    pytest.mark.req("CTX-005"),
    pytest.mark.skipif(not URL.startswith("postgresql"), reason="needs PostgreSQL"),
]
# Stand-ins for Azure's functions; a real role is created, with a password instead of a token.
AZURE = (
    "CREATE TABLE stand_in_principals (rolname text, objectid text)",
    """CREATE FUNCTION pgaadauth_list_principals(boolean)
    RETURNS TABLE (rolname text, objectid text)
    LANGUAGE sql AS 'SELECT rolname, objectid FROM stand_in_principals'""",
    """CREATE FUNCTION pgaadauth_create_principal_with_oid(
      n text, o text, t text, a boolean, m boolean)
    RETURNS text LANGUAGE plpgsql AS $$ BEGIN
      IF t <> 'service' OR a OR m THEN RAISE 'not a plain service role'; END IF;
      EXECUTE format('CREATE ROLE %I LOGIN PASSWORD %L', n, 'app');
      INSERT INTO stand_in_principals VALUES (n, o);
      RETURN 'created';
    END $$""",
)
CLEAN = (
    "DROP FUNCTION IF EXISTS pgaadauth_list_principals(boolean)",
    "DROP FUNCTION IF EXISTS pgaadauth_create_principal_with_oid(text, text, text, bool, bool)",
    "DROP TABLE IF EXISTS stand_in_principals",
)


async def run(engine: AsyncEngine, *statements: str) -> None:
    async with engine.execution_options(isolation_level="AUTOCOMMIT").connect() as db:
        for statement in statements:
            await db.execute(sa.text(statement))


@pytest.fixture
async def lab() -> AsyncIterator[tuple[dict[str, str], AsyncEngine]]:
    name = f"id-chat-{secrets.token_hex(4)}"
    database = f"chat_{secrets.token_hex(4)}"
    base = sa.make_url(URL)
    server = make_engine(base.set(database="postgres").render_as_string(hide_password=False), {})
    await run(server, *CLEAN, f'CREATE DATABASE "{database}"')
    await run(server, *AZURE)
    url = base.set(database=database)
    env = {
        "AGENT_STATE_URL": url.render_as_string(hide_password=False),
        "AGENT_STATE_APP_NAME": name,
        "AGENT_STATE_APP_OBJECT_ID": "11111111-0000",
    }
    app = make_engine(
        url.set(username=name, password="app").render_as_string(hide_password=False), {}
    )
    try:
        yield env, app
    finally:
        await app.dispose()
        await run(server, f'DROP DATABASE "{database}" WITH (FORCE)')
        await run(server, f'DROP ROLE IF EXISTS "{name}"', *CLEAN)
        await server.dispose()


async def test_the_chat_can_use_rows_and_nothing_else(
    lab: tuple[dict[str, str], AsyncEngine],
) -> None:
    env, app = lab
    await prepare(env)
    await prepare(env)  # a second rollout changes nothing
    chats = ConversationStore(app, timedelta(hours=1))
    owner = Owner("t1", "alice")
    await chats.save(owner, "c1", {"messages": []}, version=0, write="w1")
    assert [s.id for s in await chats.load(owner, 5)] == ["c1"]
    assert await NoteStore(app, timedelta(days=1), 5).list(owner) == []
    for refused in (
        "CREATE TABLE more (id int)",
        "ALTER TABLE agent_conversations ADD COLUMN more int",
        "DROP TABLE agent_notes",
        "SELECT * FROM agent_state_version",
        "CREATE ROLE other",
        "CREATE DATABASE other",
    ):
        with pytest.raises(DBAPIError):
            await run(app, refused)


async def test_a_name_taken_by_another_identity_is_refused(
    lab: tuple[dict[str, str], AsyncEngine],
) -> None:
    env, _ = lab
    await prepare(env)
    with pytest.raises(RuntimeError, match="another identity"):
        await prepare({**env, "AGENT_STATE_APP_OBJECT_ID": "22222222-0000"})
