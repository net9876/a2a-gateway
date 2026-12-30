"""``python -m agent_state.prepare``: the database of an app that signs in with its Entra identity.

Run by an administrator's identity, never by the app itself. It creates the app's role, brings the
tables up to date and lets the role read and write rows, nothing else: the app cannot change its
own schema and has no right in any other database of the server. Safe to run again.

  AGENT_STATE_URL             the app's database, with the administrator's name as user
  AGENT_STATE_ENTRA_AUTH=1    sign in with AZURE_CLIENT_ID
  AGENT_STATE_APP_NAME        role name of the app: the name of its managed identity
  AGENT_STATE_APP_OBJECT_ID   object ID of that identity
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Mapping

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine

from agent_state.store import make_engine, metadata, upgrade

log = logging.getLogger("agent_state.prepare")


async def ensure_role(server: AsyncEngine, name: str, object_id: str) -> bool:
    """True when the role is new. Azure keeps the functions in the database ``postgres``."""
    async with server.begin() as db:
        rows = await db.execute(sa.text("SELECT * FROM pgaadauth_list_principals(false)"))
        for row in rows.mappings():
            found = {k.lower(): v for k, v in row.items()}
            if found["rolname"] == name:
                # An identity that was deleted and made again has the old name and a new ID.
                if str(found["objectid"]).lower() != object_id.lower():
                    raise RuntimeError("the role belongs to another identity: drop it first")
                return False
        await db.execute(
            sa.text("SELECT pgaadauth_create_principal_with_oid(:n, :o, 'service', false, false)"),
            {"n": name, "o": object_id},
        )
        return True


async def grant(engine: AsyncEngine, name: str) -> None:
    quote = engine.dialect.identifier_preparer.quote_identifier
    role, database = quote(name), quote(engine.url.database or "")
    async with engine.begin() as db:
        await db.execute(sa.text(f"REVOKE ALL ON DATABASE {database} FROM PUBLIC"))
        await db.execute(sa.text(f"GRANT CONNECT ON DATABASE {database} TO {role}"))
        await db.execute(sa.text(f"GRANT USAGE ON SCHEMA public TO {role}"))
        for table in sorted(metadata.tables):
            await db.execute(
                sa.text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {quote(table)} TO {role}")
            )


async def prepare(env: Mapping[str, str]) -> None:
    name, object_id = env["AGENT_STATE_APP_NAME"], env["AGENT_STATE_APP_OBJECT_ID"]
    engine = make_engine(env["AGENT_STATE_URL"], env)
    url = engine.url.set(database="postgres").render_as_string(hide_password=False)
    server = make_engine(url, env)
    try:
        created = await ensure_role(server, name, object_id)
        await upgrade(engine)
        await grant(engine, name)
        log.info("database ready, role %s", "created" if created else "present")
    finally:
        await server.dispose()
        await engine.dispose()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    asyncio.run(prepare(os.environ))
