"""``modelgw db prepare``: the database of a service that signs in with its Entra identity.

Run by an administrator's identity, never by the service. It creates the service's role, runs the
migrations and lets the role read and write rows, nothing else: the service cannot change its
schema, rewrite the history of changes, or open another database. Safe to run again. The chat's
database is made the same way (agents/agent_state/prepare.py, ADR 0017); neither imports the other.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine

from modelgw.store.db import upgrade
from modelgw.store.models import Base

HISTORY = frozenset({"admin_audit"})
"""Tables whose rows are only ever added."""


async def ensure_role(server: AsyncEngine, name: str, object_id: str) -> bool:
    """True when the role is new. ``server``: the database ``postgres``, where Azure keeps these
    functions."""
    async with server.begin() as db:
        rows = await db.execute(sa.text("SELECT * FROM pgaadauth_list_principals(false)"))
        for row in rows.mappings():
            found = {k.lower(): v for k, v in row.items()}
            if found["rolname"] == name:
                # An identity that was deleted and made again has the old name and a new ID.
                if str(found["objectid"]).lower() != object_id.lower():
                    raise ValueError("the role belongs to another identity: drop it first")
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
        await db.execute(sa.text(f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO {role}"))
        for table in sorted(Base.metadata.tables):
            rights = "SELECT, INSERT" + ("" if table in HISTORY else ", UPDATE, DELETE")
            await db.execute(sa.text(f"GRANT {rights} ON {quote(table)} TO {role}"))


async def prepare(server: AsyncEngine, engine: AsyncEngine, name: str, object_id: str) -> bool:
    created = await ensure_role(server, name, object_id)
    await upgrade(engine)
    await grant(engine, name)
    return created
