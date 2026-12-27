"""What every change of the registry database shares: one writer at a time, an audit row, and
a new generation that tells the replicas to reload (REG-007)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from a2agw.store import models as m

# Serialises writers of several replicas on PostgreSQL ("A2AG").
_LOCK = 0x41324147


async def lock_registry(session: AsyncSession) -> None:
    """Held until the transaction ends. Never make a network call while holding it."""
    if session.get_bind().dialect.name == "postgresql":
        await session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _LOCK})


def audit_change(
    session: AsyncSession,
    actor: str,
    action: str,
    target: str,
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
) -> None:
    session.add(m.AdminAudit(actor=actor, action=action, target=target, before=before, after=after))


async def bump(session: AsyncSession) -> None:
    state = await session.get(m.RegistryState, 1, with_for_update=True)
    if state is None:
        session.add(m.RegistryState(id=1, generation=1, updated_at=m.utcnow()))
        return
    state.generation += 1
    state.updated_at = m.utcnow()
