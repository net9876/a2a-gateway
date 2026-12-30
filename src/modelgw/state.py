"""What a replica holds: the registry in force, blocked deployments and used keys.

With a database all replicas share it and poll the registry's generation. Without one there is a
single replica, for local runs and tests.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import timedelta
from typing import Protocol

import anyio
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from a2agw.store.db import sessionmaker, transaction
from modelgw.registry.manifests import ModelRegistry
from modelgw.store import models as m
from modelgw.store import registry as store

log = logging.getLogger(__name__)


def dispatch_key(principal_key: str, key: str) -> str:
    """Per caller and user, so that nobody can use up or probe another one's keys."""
    return hashlib.sha256(f"{principal_key}\n{key}".encode()).hexdigest()


class State(Protocol):
    @property
    def registry(self) -> ModelRegistry | None:
        """None until it was loaded: then no model is called (MGW-005)."""
        ...

    async def first_use(self, key: str) -> bool:
        """Record a key. False if it was there already."""
        ...

    async def block(self, deployment: str, reason: str) -> None:
        """Stop a deployment on all replicas until an administrator lifts it (MGW-014)."""
        ...


class MemoryState:
    def __init__(self, registry: ModelRegistry) -> None:
        self._registry = registry
        self._keys: set[str] = set()

    @property
    def registry(self) -> ModelRegistry:
        return self._registry

    async def first_use(self, key: str) -> bool:
        if key in self._keys:
            return False
        self._keys.add(key)
        return True

    async def block(self, deployment: str, reason: str) -> None:
        stopped = self._registry.suspended | {("deployment", deployment)}
        self._registry = self._registry.with_suspensions(stopped)


class SqlState:
    def __init__(
        self, engine: AsyncEngine, *, allow_fixtures: bool = False, retention_days: int = 7
    ) -> None:
        self.sessions = sessionmaker(engine)
        self._fixtures = allow_fixtures
        self._retention = timedelta(days=retention_days)
        self._lock = anyio.Lock()
        self._snapshot: store.Snapshot | None = None

    @property
    def registry(self) -> ModelRegistry | None:
        return self._snapshot.registry if self._snapshot else None

    @property
    def generation(self) -> int | None:
        return self._snapshot.generation if self._snapshot else None

    async def refresh(self) -> None:
        """Load the registry if its generation moved. Shutdown never cuts a query half-way."""
        with anyio.CancelScope(shield=True):
            async with self._lock, self.sessions() as session:
                if await store.generation(session) != self.generation:
                    self._snapshot = await store.load(session, allow_fixtures=self._fixtures)

    async def run(self, interval: float) -> None:
        elapsed = 0.0
        while True:
            await anyio.sleep(interval)
            elapsed += interval
            try:
                await self.refresh()
                if elapsed >= 3600:
                    await self.prune()
                    elapsed = 0.0
            except Exception:  # keep the last good registry
                log.exception("registry refresh failed")

    async def prune(self) -> None:
        async with transaction(self.sessions) as session:
            old = m.utcnow() - self._retention
            await session.execute(delete(m.Dispatch).where(m.Dispatch.created_at < old))

    async def first_use(self, key: str) -> bool:
        try:
            async with transaction(self.sessions) as session:
                session.add(m.Dispatch(key=key))
        except IntegrityError:
            return False
        return True

    async def block(self, deployment: str, reason: str) -> None:
        snapshot = self._snapshot
        if snapshot is not None:  # here at once, whatever happens to the database
            stopped = snapshot.registry.suspended | {("deployment", deployment)}
            self._snapshot = store.Snapshot(
                snapshot.generation, snapshot.registry.with_suspensions(stopped)
            )
        async with transaction(self.sessions) as session:
            await store.suspend(
                session, "deployment", deployment, reason=reason, actor="system:model-check"
            )
