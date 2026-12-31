"""Model registry in the database: apply, kill switch, history, comparison with Azure."""

from __future__ import annotations

import copy
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from a2agw.store.db import make_engine, sessionmaker, transaction
from modelgw.cli import main
from modelgw.registry.drift import compare, fetch, processing_of
from modelgw.registry.eligibility import refusals
from modelgw.registry.manifests import Documents, ManifestError, load_registry, read_documents
from modelgw.store import db
from modelgw.store import registry as store
from tests.test_model_registry import LAB, SAMPLES, TODAY

TABLES = [
    "decision",
    "dispatch",
    "manifest",
    "suspension",
    "admin_audit",
    "registry_state",
    "alembic_version",
]


@pytest.fixture
async def engine(tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    """SQLite, or PostgreSQL from A2AGW_TEST_DATABASE_URL (emptied first)."""
    url = os.environ.get("A2AGW_TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path / 'm.db'}"
    e = make_engine(url)
    cascade = " CASCADE" if e.dialect.name == "postgresql" else ""
    async with e.begin() as conn:
        for table in TABLES:
            await conn.execute(text(f"DROP TABLE IF EXISTS {table}{cascade}"))
    await db.upgrade(e)
    yield e
    await e.dispose()


@pytest.fixture
def docs() -> Documents:
    return copy.deepcopy(read_documents(SAMPLES))


async def _apply(e: AsyncEngine, d: Documents, release: int | None = None) -> store.ApplyResult:
    async with transaction(sessionmaker(e)) as s:
        return await store.apply_all(s, d, actor="test", release=release, allow_fixtures=True)


async def _load(e: AsyncEngine) -> store.Snapshot:
    async with sessionmaker(e)() as s:
        return await store.load(s, allow_fixtures=True)


async def _changes(e: AsyncEngine) -> list[dict[str, Any]]:
    async with sessionmaker(e)() as s:
        return await store.changes(s, 1000)


@pytest.mark.req("MGW-011")
async def test_apply_is_audited_and_idempotent(engine: AsyncEngine, docs: Documents) -> None:
    first = await _apply(engine, docs)
    assert len(first.changes) == 13  # 3 models, 3 prices, 3 deployments, 2 profiles, 1 caller, 1
    assert len(await _changes(engine)) == 13
    snap = await _load(engine)
    assert snap.generation == 1
    assert snap.registry == load_registry(SAMPLES, allow_fixtures=True)
    assert (await _apply(engine, docs)).changes == []
    assert (await _load(engine)).generation == 1


@pytest.mark.req("MGW-011")
async def test_one_refused_change_stops_all(engine: AsyncEngine, docs: Documents) -> None:
    await _apply(engine, docs)
    docs.items["callers"]["demo-agent"]["description"] = "changed"
    docs.items["prices"]["fixture-small"]["valid_until"] = "2098-01-01"
    with pytest.raises(store.ApplyError, match="needs a new version"):
        await _apply(engine, docs)
    assert (await _load(engine)).generation == 1
    docs.items["prices"]["fixture-small"]["version"] = 2
    assert (await _apply(engine, docs)).changes == [
        "callers demo-agent: update",
        "prices fixture-small: update",
    ]
    last = (await _changes(engine))[0]
    assert (last["before"]["version"], last["after"]["version"]) == (1, 2)


@pytest.mark.req("MGW-011")
async def test_older_release_changes_nothing(engine: AsyncEngine, docs: Documents) -> None:
    await _apply(engine, docs, release=20)
    docs.items["callers"]["demo-agent"]["description"] = "old"
    assert (await _apply(engine, docs, release=10)).skipped
    assert (await _load(engine)).generation == 1
    assert (await _apply(engine, docs, release=20)).changes


@pytest.mark.req("MGW-011")
async def test_retired_stays_retired_even_without_its_file(
    engine: AsyncEngine, docs: Documents
) -> None:
    await _apply(engine, docs)
    bedrock = docs.items["deployments"]["fixture-bedrock"]
    bedrock["state"] = "retired"
    await _apply(engine, docs)
    del docs.items["deployments"]["fixture-bedrock"]
    assert (await _apply(engine, docs)).changes == ["deployments fixture-bedrock: remove"]
    assert "fixture-bedrock" not in (await _load(engine)).registry.deployments
    docs.items["deployments"]["fixture-bedrock"] = {**bedrock, "state": "approved"}
    with pytest.raises(store.ApplyError, match="retired -> approved"):
        await _apply(engine, docs)
    docs.items["deployments"]["fixture-bedrock"] = bedrock
    assert (await _apply(engine, docs)).changes == ["deployments fixture-bedrock: restore"]


@pytest.mark.req("MGW-010")
async def test_fixtures_never_reach_a_strict_database(engine: AsyncEngine, docs: Documents) -> None:
    async with sessionmaker(engine)() as s:
        with pytest.raises(ManifestError, match="fixtures"):
            await store.apply_all(s, docs, actor="test")
        with pytest.raises(store.RegistryStoreError, match="no registry"):
            await store.load(s)


@pytest.mark.req("MGW-013")
@pytest.mark.parametrize(
    ("kind", "target"), [("deployment", "fixture-small"), ("model", "fixture-small")]
)
async def test_suspension_and_its_end(
    engine: AsyncEngine, docs: Documents, kind: str, target: str
) -> None:
    await _apply(engine, docs)
    async with transaction(sessionmaker(engine)) as s:
        row = await store.suspend(s, kind, target, reason="wrong answers", actor="test")
        assert (await store.suspend(s, kind, target, reason="again", actor="x")).id == row.id
    snap = await _load(engine)
    assert snap.generation == 2
    assert refusals(snap.registry.deployments["fixture-small"], TODAY) == ("suspended",)
    assert refusals(snap.registry.deployments["fixture-large"], TODAY) == ()
    await _apply(engine, docs)  # a new start does not lift it
    assert ("deployment", "fixture-small") in (await _load(engine)).registry.suspended or (
        kind == "model"
    )
    async with transaction(sessionmaker(engine)) as s:
        await store.lift(s, row.id, actor="test")
    after = await _load(engine)
    assert (after.generation, after.registry.suspended) == (3, frozenset())
    assert [c["action"] for c in (await _changes(engine))[:2]] == [
        f"{kind}.reinstate",
        f"{kind}.suspend",
    ]


@pytest.mark.req("MGW-013")
async def test_suspend_checks_its_input(engine: AsyncEngine, docs: Documents) -> None:
    await _apply(engine, docs)
    async with sessionmaker(engine)() as s:
        with pytest.raises(store.NotFound):
            await store.suspend(s, "profile", "nobody", reason="x", actor="test")
        with pytest.raises(store.RegistryStoreError, match="reason"):
            await store.suspend(s, "profile", "standard", reason=" ", actor="test")
        with pytest.raises(store.RegistryStoreError, match="kind"):
            await store.suspend(s, "price", "fixture-small", reason="x", actor="test")
        with pytest.raises(store.NotFound):
            await store.lift(s, 99, actor="test")


@pytest.mark.req("MGW-011")
async def test_history_cannot_be_rewritten(engine: AsyncEngine, docs: Documents) -> None:
    if engine.dialect.name != "postgresql":
        pytest.skip("PostgreSQL trigger")
    await _apply(engine, docs)
    for statement in ("DELETE FROM admin_audit", "UPDATE admin_audit SET actor = 'x'"):
        with pytest.raises(DBAPIError, match="append-only"):
            async with engine.begin() as conn:
                await conn.execute(text(statement))


async def test_migration_can_be_undone(engine: AsyncEngine) -> None:
    await db.downgrade(engine, "base")
    await db.upgrade(engine)


def test_cli_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MODELGW_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'cli.db'}")
    monkeypatch.setenv("MODELGW_REGISTRY_DIR", str(LAB))
    assert main(["db", "upgrade"]) == 0
    assert main(["manifest", "apply", "--dry-run"]) == 0
    assert "nothing written" in capsys.readouterr().out
    assert main(["manifest", "apply"]) == 0
    assert "deployments lab-gpt-4.1-mini: create" in capsys.readouterr().out
    assert main(["manifest", "apply"]) == 0
    assert "no changes" in capsys.readouterr().out
    assert main(["suspend", "profile", "standard", "--reason", "test"]) == 0
    assert main(["reinstate", "1"]) == 0
    assert main(["reinstate", "1"]) == 1
    monkeypatch.delenv("MODELGW_DATABASE_URL")
    assert main(["suspensions"]) == 1


# --- comparison with Azure ------------------------------------------------------------------


def _live(name: str, model: str, version: str, sku: str, capacity: int, upgrade: str) -> Any:
    return {
        "name": name,
        "sku": {"name": sku, "capacity": capacity},
        "properties": {
            "model": {"name": model, "version": version},
            "versionUpgradeOption": upgrade,
        },
    }


@pytest.mark.req("MGW-014")
def test_drift_reports_each_difference() -> None:
    listing = [
        _live("gpt-4.1-mini", "gpt-4.1-mini", "2026-01-01", "GlobalStandard", 50, "NoAutoUpgrade"),
        _live("gpt-5-nano", "gpt-5-nano", "2025-08-07", "DataZoneStandard", 250, "NoAutoUpgrade"),
        _live(
            "gpt-5-mini",
            "gpt-5-mini",
            "2025-08-07",
            "GlobalStandard",
            150,
            "OnceNewDefaultVersionAvailable",
        ),
        _live("surprise", "gpt-5-mini", "1", "GlobalStandard", 1, "NoAutoUpgrade"),
    ]
    found = [
        (f.level, f.deployment, f.text) for f in compare(load_registry(LAB), "lab-foundry", listing)
    ]
    assert found == [
        ("differs", "lab-gpt-4.1-mini", "version is 2026-01-01, registered is 2025-04-14"),
        ("differs", "lab-gpt-4.1-mini", "processing is global, registered is region"),
        (
            "differs",
            "lab-gpt-4.1-mini",
            "quota is 50000 tokens per minute, registered is 100000",
        ),
        (
            "warning",
            "lab-gpt-5-mini",
            "Azure may change the version by itself (OnceNewDefaultVersionAvailable)",
        ),
        ("differs", "lab-text-embedding-3-small", "does not exist at the provider"),
        ("warning", "surprise", "is not in the registry"),
    ]


@pytest.mark.req("MGW-014")
def test_deployment_types() -> None:
    assert processing_of("DataZoneStandard", "eastus2") == "us"
    assert processing_of("DataZoneStandard", "swedencentral") == "eu"
    assert processing_of("Standard", "eastus") == "region"
    assert processing_of("DeveloperTier", "eastus") is None


def test_the_sign_in_goes_only_to_azure() -> None:
    def answer(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"value": [], "nextLink": "https://elsewhere.example/x"})

    with httpx.Client(transport=httpx.MockTransport(answer)) as client:
        with pytest.raises(ValueError, match="next page"):
            fetch("/subscriptions/s/accounts/a", "t", client)
        with pytest.raises(ValueError, match="resource ID"):
            fetch(".elsewhere.example/", "t", client)
