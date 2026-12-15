"""Who owns which task and context (TSK-001..004).

Every task and context ID the gateway sees is bound to the alias it came from and the
caller that caused it. Lookups that do not match both are treated as "not found" (D3).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

import anyio


@dataclass(frozen=True, slots=True)
class Owner:
    alias: str
    owner_key: str


class OwnershipStore(Protocol):
    async def task_owner(self, task_id: str) -> Owner | None: ...
    async def context_owner(self, context_id: str) -> Owner | None: ...
    async def claim_task(self, task_id: str, owner: Owner) -> bool:
        """Record ``owner`` for a new task; False if the task belongs to someone else."""
        ...

    async def claim_context(self, context_id: str, owner: Owner) -> bool: ...


class InMemoryOwnershipStore:
    """Single-replica store for M1 (PostgreSQL in M2)."""

    def __init__(self) -> None:
        self._tasks: dict[str, Owner] = {}
        self._contexts: dict[str, Owner] = {}
        self._lock = anyio.Lock()

    async def task_owner(self, task_id: str) -> Owner | None:
        return self._tasks.get(task_id)

    async def context_owner(self, context_id: str) -> Owner | None:
        return self._contexts.get(context_id)

    async def claim_task(self, task_id: str, owner: Owner) -> bool:
        async with self._lock:
            current = self._tasks.setdefault(task_id, owner)
            return current == owner

    async def claim_context(self, context_id: str, owner: Owner) -> bool:
        async with self._lock:
            current = self._contexts.setdefault(context_id, owner)
            return current == owner


async def owns_task(store: OwnershipStore, task_id: str, owner: Owner) -> bool:
    return await store.task_owner(task_id) == owner


async def may_use_context(store: OwnershipStore, context_id: str, owner: Owner) -> bool:
    """A context is usable if it is new or already the caller's (TSK-003)."""
    current = await store.context_owner(context_id)
    return current is None or current == owner
