"""Who owns which task and context (TSK-001..005).

Every task and context ID the gateway sees is bound to the alias it came from and the
caller that caused it. Lookups that do not match both are treated as "not found" (D3).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

import anyio


@dataclass(frozen=True, slots=True)
class Owner:
    alias: str
    owner_key: str


@dataclass(frozen=True, slots=True)
class TaskPage:
    task_ids: list[str]
    total: int


class OwnershipStore(Protocol):
    async def task_owner(self, task_id: str) -> Owner | None: ...
    async def context_owner(self, context_id: str) -> Owner | None: ...
    async def claim_task(self, task_id: str, owner: Owner, context_id: str = "") -> bool:
        """Record ``owner`` for a task; False if the task belongs to someone else."""
        ...

    async def claim_context(self, context_id: str, owner: Owner) -> bool: ...
    async def list_tasks(
        self, owner: Owner, *, context_id: str = "", offset: int = 0, limit: int = 50
    ) -> TaskPage:
        """The owner's tasks for one alias, newest first (TSK-005)."""
        ...

    async def prune(self, older_than: datetime) -> int:
        """Forget tasks and contexts recorded before ``older_than`` (retention)."""
        ...


@dataclass(slots=True)
class _Entry:
    owner: Owner
    context_id: str
    created_at: datetime


class InMemoryOwnershipStore:
    """Single-replica store: local runs and tests. Deployments use ``SqlOwnershipStore``."""

    def __init__(self) -> None:
        self._tasks: dict[str, _Entry] = {}
        self._contexts: dict[str, _Entry] = {}
        self._lock = anyio.Lock()

    async def task_owner(self, task_id: str) -> Owner | None:
        entry = self._tasks.get(task_id)
        return entry.owner if entry else None

    async def context_owner(self, context_id: str) -> Owner | None:
        entry = self._contexts.get(context_id)
        return entry.owner if entry else None

    async def claim_task(self, task_id: str, owner: Owner, context_id: str = "") -> bool:
        async with self._lock:
            entry = self._tasks.setdefault(task_id, _Entry(owner, context_id, datetime.now(UTC)))
            return entry.owner == owner

    async def claim_context(self, context_id: str, owner: Owner) -> bool:
        async with self._lock:
            entry = self._contexts.setdefault(
                context_id, _Entry(owner, context_id, datetime.now(UTC))
            )
            return entry.owner == owner

    async def list_tasks(
        self, owner: Owner, *, context_id: str = "", offset: int = 0, limit: int = 50
    ) -> TaskPage:
        ids = [
            task_id
            for task_id, e in reversed(self._tasks.items())
            if e.owner == owner and (not context_id or e.context_id == context_id)
        ]
        return TaskPage(task_ids=ids[offset : offset + limit], total=len(ids))

    async def prune(self, older_than: datetime) -> int:
        async with self._lock:
            old_tasks = [k for k, e in self._tasks.items() if e.created_at < older_than]
            old_ctx = [k for k, e in self._contexts.items() if e.created_at < older_than]
            for k in old_tasks:
                del self._tasks[k]
            for k in old_ctx:
                del self._contexts[k]
            return len(old_tasks) + len(old_ctx)


async def owns_task(store: OwnershipStore, task_id: str, owner: Owner) -> bool:
    return await store.task_owner(task_id) == owner


async def may_use_context(store: OwnershipStore, context_id: str, owner: Owner) -> bool:
    """A context is usable if it is new or already the caller's (TSK-003)."""
    current = await store.context_owner(context_id)
    return current is None or current == owner
