"""Registry propagation to every replica (REG-007). Pattern from MCP Gateway ADR 0005.

Each replica reads ``registry_state.generation`` every ``registry_refresh_seconds`` and
reloads the registry and active suspensions when it moved. Polling works on PostgreSQL and
SQLite and needs no long-lived connection. The replica that served an admin request
refreshes at once.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

import anyio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from a2agw.store import registry as store

log = logging.getLogger(__name__)

OnChange = Callable[[store.Snapshot], Awaitable[None]]


class RegistrySync:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], on_change: OnChange) -> None:
        self._sessions = sessions
        self._on_change = on_change
        self._lock = anyio.Lock()
        self.generation: int | None = None

    async def refresh(self, *, force: bool = False) -> bool:
        """Reload if the generation moved (or ``force``). Shielded: shutdown never cuts a
        database call half-way. Returns whether a new snapshot was applied."""
        applied = False
        with anyio.CancelScope(shield=True):
            async with self._lock:
                async with self._sessions() as session:
                    gen = await store.generation(session)
                    snapshot = None
                    if force or gen != self.generation:
                        snapshot = await store.load(session)
                if snapshot is not None:
                    await self._on_change(snapshot)
                    self.generation = snapshot.generation
                    applied = True
        return applied

    async def run(self, interval: float) -> None:
        while True:
            await anyio.sleep(interval)
            try:
                await self.refresh()
            except Exception:  # keep serving the last good registry
                log.exception("registry refresh failed")
