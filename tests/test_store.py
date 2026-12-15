"""Ownership store contract (TSK-004), in memory and in SQL.

SQL runs on SQLite by default; CI also runs it on PostgreSQL via A2AGW_TEST_DATABASE_URL.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import anyio
import pytest
from sqlalchemy import text

from a2agw.store.db import make_engine, upgrade
from a2agw.tasks.ownership import InMemoryOwnershipStore, Owner, OwnershipStore
from a2agw.tasks.sql import SqlOwnershipStore

pytestmark = pytest.mark.req("TSK-004")

A = Owner("echo", "agent:client-a")
B = Owner("echo", "agent:client-b")


@pytest.fixture(params=["memory", "sql"])
async def store(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[OwnershipStore]:
    if request.param == "memory":
        yield InMemoryOwnershipStore()
        return
    url = os.environ.get("A2AGW_TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path / 'o.db'}"
    engine = make_engine(url)
    async with engine.begin() as conn:
        for table in ("owned_tasks", "owned_contexts", "alembic_version"):
            await conn.execute(text(f"DROP TABLE IF EXISTS {table}"))
    await upgrade(engine)
    yield SqlOwnershipStore(engine)
    await engine.dispose()


async def test_first_claim_wins(store: OwnershipStore) -> None:
    assert await store.claim_task("t1", A, "c1")
    assert await store.claim_task("t1", A, "c1")  # idempotent for the owner
    assert not await store.claim_task("t1", B, "c1")
    assert await store.task_owner("t1") == A
    assert await store.claim_context("c1", A)
    assert not await store.claim_context("c1", B)
    assert await store.context_owner("c1") == A
    assert await store.task_owner("nope") is None


async def test_concurrent_claims_agree_on_one_owner(store: OwnershipStore) -> None:
    results: dict[str, bool] = {}

    async def claim(owner: Owner) -> None:
        results[owner.owner_key] = await store.claim_task("race", owner)

    async with anyio.create_task_group() as tg:
        for i in range(8):
            tg.start_soon(claim, Owner("echo", f"agent:c{i}"))
    assert sum(results.values()) == 1


@pytest.mark.req("TSK-005")
async def test_list_is_per_owner_and_alias_newest_first(store: OwnershipStore) -> None:
    for i in range(5):
        await store.claim_task(f"a{i}", A, "ctx-1" if i % 2 else "ctx-2")
        await anyio.sleep(0.002)  # distinct timestamps on coarse clocks
    await store.claim_task("b0", B)
    await store.claim_task("x0", Owner("legacy", A.owner_key))

    page = await store.list_tasks(A, limit=2)
    assert page.task_ids == ["a4", "a3"] and page.total == 5
    page = await store.list_tasks(A, offset=4, limit=2)
    assert page.task_ids == ["a0"]
    page = await store.list_tasks(A, context_id="ctx-1")
    assert page.task_ids == ["a3", "a1"] and page.total == 2
    assert (await store.list_tasks(B)).task_ids == ["b0"]


async def test_prune(store: OwnershipStore) -> None:
    await store.claim_task("t", A)
    await store.claim_context("c", A)
    assert await store.prune(datetime.now(UTC) - timedelta(days=1)) == 0
    assert await store.prune(datetime.now(UTC) + timedelta(seconds=1)) == 2
    assert await store.task_owner("t") is None
