"""Registry in the database, approval through Git, kill switch and admin API (M2e: REG-007)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from a2agw.registry.manifests import ManifestError
from a2agw.store import models as m
from a2agw.store import registry as store
from a2agw.store.db import sessionmaker, transaction
from tests.conftest import CLIENT_IDS, Harness, msg_v10

pytestmark = pytest.mark.req("REG-007")

ADMIN = "A2a.Admin"


def _url(engine: AsyncEngine) -> str:
    return engine.url.render_as_string(hide_password=False)


def _read(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _edit(path: Path, **changes: Any) -> None:
    doc = _read(path)
    doc.update(changes)
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


@asynccontextmanager
async def running(h: Harness) -> AsyncIterator[Harness]:
    """Run the app's lifespan: start-up apply, first load, background poll."""
    async with h.app.router.lifespan_context(h.app):
        yield h


def admin_headers(
    h: Harness, caller: str = "caller-c", roles: list[str] | None = None
) -> dict[str, str]:
    token = h.keys.token(CLIENT_IDS[caller], roles=[ADMIN] if roles is None else roles)
    return {"Authorization": f"Bearer {token}"}


async def _send(h: Harness, alias: str = "echo", caller: str = "caller-a") -> int:
    resp = await h.gw.post(
        f"/agents/{alias}",
        json={"jsonrpc": "2.0", "id": "1", "method": "SendMessage", "params": msg_v10("hi")},
        headers=h.headers(caller),
    )
    return resp.status_code


@pytest.fixture
async def db_harness(
    harness: Callable[..., Any], sql_engine: AsyncEngine, tmp_path: Path
) -> Callable[..., Any]:
    async def make(**kw: Any) -> Harness:
        return await harness(
            database_url=_url(sql_engine), registry_dir=tmp_path / "registry", **kw
        )

    return make


# --- apply ------------------------------------------------------------------------------


async def _apply(
    engine: AsyncEngine, root: Path, actor: str = "test", release: int | None = None
) -> store.ApplyResult:
    async with transaction(sessionmaker(engine)) as s:
        return await store.apply_all(s, root, actor=actor, release=release)


async def _rows(engine: AsyncEngine, model: Any) -> list[Any]:
    async with sessionmaker(engine)() as s:
        return list(await s.scalars(select(model)))


async def _generation(engine: AsyncEngine) -> int:
    async with sessionmaker(engine)() as s:
        return await store.generation(s)


@pytest.fixture
def registry_dir(tmp_path: Path) -> Path:
    root = tmp_path / "registry"
    from tests.conftest import AGENT_URLS, write_registry
    from tests.conftest import build_registry as fixture_registry

    cards = {alias: {"name": alias} for alias in AGENT_URLS}
    write_registry(root, fixture_registry(cards, echo="0" * 64, legacy="1" * 64))
    return root


async def test_apply_is_audited_and_idempotent(sql_engine: AsyncEngine, registry_dir: Path) -> None:
    first = await _apply(sql_engine, registry_dir, actor="cli:owner")
    assert first.changes == [
        "caller caller-a: created",
        "caller caller-b: created",
        "caller caller-c: created",
        "agent echo: created (approved)",
        "agent legacy: created (approved)",
    ]
    audit = await _rows(sql_engine, m.AdminAudit)
    assert len(audit) == 5
    assert {a.actor for a in audit} == {"cli:owner"}
    assert all(a.before is None and a.after for a in audit)
    gen = await _generation(sql_engine)
    assert gen == 1

    again = await _apply(sql_engine, registry_dir)
    assert again.changes == []
    assert len(await _rows(sql_engine, m.AdminAudit)) == 5
    assert await _generation(sql_engine) == gen


async def test_changed_manifest_records_before_and_after(
    sql_engine: AsyncEngine, registry_dir: Path
) -> None:
    await _apply(sql_engine, registry_dir)
    _edit(registry_dir / "agents" / "echo.yaml", allowed_callers=["caller-a"])
    result = await _apply(sql_engine, registry_dir, actor="cli:owner")
    assert result.changes == ["agent echo: updated"]
    last = (await _rows(sql_engine, m.AdminAudit))[-1]
    assert (last.action, last.target, last.actor) == ("agent.update", "echo", "cli:owner")
    assert last.before["manifest"]["allowed_callers"] == ["caller-a", "caller-b"]
    assert last.after["manifest"]["allowed_callers"] == ["caller-a"]


async def test_forbidden_transition_aborts_the_whole_apply(
    sql_engine: AsyncEngine, registry_dir: Path
) -> None:
    await _apply(sql_engine, registry_dir)
    _edit(registry_dir / "agents" / "legacy.yaml", state="retired")
    await _apply(sql_engine, registry_dir)
    gen = await _generation(sql_engine)
    audit_rows = len(await _rows(sql_engine, m.AdminAudit))

    _edit(registry_dir / "agents" / "legacy.yaml", state="approved")  # retired is final
    _edit(registry_dir / "agents" / "echo.yaml", name="renamed in the same apply")
    with pytest.raises(store.ApplyError, match="retired -> approved is not allowed"):
        await _apply(sql_engine, registry_dir)
    echo = next(r for r in await _rows(sql_engine, m.RegistryAgent) if r.alias == "echo")
    assert echo.manifest["name"] == "echo"  # nothing of the refused apply was written
    assert len(await _rows(sql_engine, m.AdminAudit)) == audit_rows
    assert await _generation(sql_engine) == gen


async def test_invalid_manifests_write_nothing(sql_engine: AsyncEngine, registry_dir: Path) -> None:
    _edit(registry_dir / "agents" / "echo.yaml", allowed_callers=["nobody"])
    with pytest.raises(ManifestError, match="unknown callers"):
        await _apply(sql_engine, registry_dir)
    assert await _rows(sql_engine, m.RegistryAgent) == []


async def test_removed_manifests_retire_agents_and_delete_callers(
    sql_engine: AsyncEngine, registry_dir: Path
) -> None:
    await _apply(sql_engine, registry_dir)
    (registry_dir / "agents" / "legacy.yaml").unlink()
    (registry_dir / "callers" / "caller-c.yaml").unlink()
    result = await _apply(sql_engine, registry_dir)
    assert result.changes == [
        "caller caller-c: deleted (manifest removed)",
        "agent legacy: retired (manifest removed)",
    ]
    async with sessionmaker(sql_engine)() as s:
        snap = await store.load(s)
    assert snap.registry.agents["legacy"].state == "retired"
    assert "caller-c" not in snap.registry.callers
    assert (await _apply(sql_engine, registry_dir)).changes == []


async def test_agent_retired_by_absence_comes_back_with_its_manifest(
    sql_engine: AsyncEngine, registry_dir: Path
) -> None:
    await _apply(sql_engine, registry_dir)
    manifest = registry_dir / "agents" / "legacy.yaml"
    content = manifest.read_text(encoding="utf-8")
    manifest.unlink()
    await _apply(sql_engine, registry_dir)

    manifest.write_text(content, encoding="utf-8")
    result = await _apply(sql_engine, registry_dir, actor="cli:owner")
    assert result.changes == ["agent legacy: restored (approved)"]
    last = (await _rows(sql_engine, m.AdminAudit))[-1]
    assert (last.action, last.target, last.actor) == ("agent.restore", "legacy", "cli:owner")
    assert (last.before["state"], last.after["state"]) == ("retired", "approved")

    _edit(manifest, state="retired")  # said in the manifest: final, also after a restore
    await _apply(sql_engine, registry_dir)
    _edit(manifest, state="approved")
    with pytest.raises(store.ApplyError, match="retired -> approved is not allowed"):
        await _apply(sql_engine, registry_dir)


async def test_older_release_changes_nothing(sql_engine: AsyncEngine, registry_dir: Path) -> None:
    """The rollout of 2026-12-19: the old revision woke up and retired the new agent."""
    await _apply(sql_engine, registry_dir, release=200)
    gen = await _generation(sql_engine)
    audit_rows = len(await _rows(sql_engine, m.AdminAudit))

    manifest = registry_dir / "agents" / "legacy.yaml"
    content = manifest.read_text(encoding="utf-8")
    manifest.unlink()  # the old image does not know this agent
    for old in (100, 0):  # 0: an image without a stamp
        result = await _apply(sql_engine, registry_dir, release=old)
        assert result.changes == []
        assert result.skipped and "older than 200" in result.skipped
    assert await _generation(sql_engine) == gen
    assert len(await _rows(sql_engine, m.AdminAudit)) == audit_rows

    manifest.write_text(content, encoding="utf-8")
    assert (await _apply(sql_engine, registry_dir, release=200)).changes == []  # a restart
    manifest.unlink()
    result = await _apply(sql_engine, registry_dir, release=300)
    assert result.changes == ["agent legacy: retired (manifest removed)"]


async def test_old_revision_waking_up_serves_the_newer_registry(
    db_harness: Callable[..., Any], tmp_path: Path
) -> None:
    async with running(await db_harness(settings_extra={"registry_release": 200})) as new:
        assert await _send(new, alias="legacy") == 200
    old = await db_harness(settings_extra={"registry_release": 100})
    (tmp_path / "registry" / "agents" / "legacy.yaml").unlink()
    async with running(old):
        assert await _send(old, alias="legacy") == 200
        resp = await old.gw.post("/admin/v1/manifests/apply", json={}, headers=admin_headers(old))
        assert resp.json()["changes"] == []
        assert "older than 200" in resp.json()["skipped"]


async def test_kill_switch_is_audited_and_applied_on_load(
    sql_engine: AsyncEngine, registry_dir: Path
) -> None:
    await _apply(sql_engine, registry_dir)
    sessions = sessionmaker(sql_engine)
    async with transaction(sessions) as s:
        with pytest.raises(store.NotFound):
            await store.suspend(s, "agent", "nope", reason="x", actor="t")
        with pytest.raises(store.RegistryStoreError, match="reason"):
            await store.suspend(s, "agent", "echo", reason=" ", actor="t")
        with pytest.raises(store.RegistryStoreError, match="kind"):
            await store.suspend(s, "user", "echo", reason="x", actor="t")
    async with transaction(sessions) as s:
        agent = await store.suspend(s, "agent", "echo", reason="incident 1", actor="caller:ops")
        same = await store.suspend(s, "agent", "echo", reason="again", actor="caller:ops")
        assert same.id == agent.id  # idempotent
        await store.suspend(s, "caller", "caller-b", reason="leaked secret", actor="caller:ops")
    async with sessions() as s:
        snap = await store.load(s)
    reg = snap.registry
    assert reg.suspended.agents == {"echo"} and reg.suspended.callers == {"caller-b"}
    assert reg.agents["echo"].state == "suspended"
    assert "caller-b" not in reg.agents["legacy"].allowed_callers  # refused by any PDP

    async with transaction(sessions) as s:
        await store.lift(s, agent.id, actor="caller:ops")
        with pytest.raises(store.NotFound):
            await store.lift(s, agent.id, actor="caller:ops")
    async with sessions() as s:
        snap = await store.load(s)
    assert snap.registry.agents["echo"].state == "approved"
    actions = [a.action for a in await _rows(sql_engine, m.AdminAudit)][-3:]
    assert actions == ["agent.suspend", "caller.suspend", "agent.reinstate"]


async def test_admin_audit_is_append_only_on_postgresql(
    sql_engine: AsyncEngine, registry_dir: Path
) -> None:
    if sql_engine.dialect.name != "postgresql":
        pytest.skip("trigger exists on PostgreSQL only")
    await _apply(sql_engine, registry_dir)
    for statement in ("UPDATE admin_audit SET actor = 'x'", "DELETE FROM admin_audit"):
        with pytest.raises(Exception, match="append-only"):
            async with sql_engine.begin() as conn:
                await conn.execute(text(statement))


async def test_migrations_match_models(sql_engine: AsyncEngine) -> None:
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    def diff(conn: Any) -> list[Any]:
        return compare_metadata(MigrationContext.configure(conn), m.Base.metadata)

    async with sql_engine.connect() as conn:
        assert await conn.run_sync(diff) == []


# --- gateway with the registry in the database ------------------------------------------


async def test_gateway_serves_the_applied_registry(db_harness: Callable[..., Any]) -> None:
    h = await db_harness()
    async with running(h):
        assert await _send(h) == 200
        ready = await h.gw.get("/readyz")
        assert ready.json()["approved_agents"] == 2
        assert any(e.event == "registry.reloaded" for e in h.audit.events)


async def test_admin_api_requires_a_registered_caller_with_the_admin_role(
    db_harness: Callable[..., Any],
) -> None:
    h = await db_harness()
    async with running(h):
        assert (await h.gw.get("/admin/v1/agents")).status_code == 401
        no_role = await h.gw.get("/admin/v1/agents", headers=admin_headers(h, roles=[]))
        assert no_role.status_code == 403
        user = h.keys.token("host-app", scp="A2A.Access", oid="user-1", roles=[ADMIN])
        as_user = await h.gw.get("/admin/v1/agents", headers={"Authorization": f"Bearer {user}"})
        assert as_user.status_code == 403
        ok = await h.gw.get("/admin/v1/agents", headers=admin_headers(h))
        assert ok.status_code == 200
        body = ok.json()
        assert [a["alias"] for a in body["agents"]] == ["echo", "legacy"]
        assert body["generation"] == 1
    denied = [e for e in h.audit.events if e.event == "admin.agents.list"]
    assert [e.policy_id for e in denied] == [
        "a2agw.role_required",
        "a2agw.principal_type",
        "a2agw.admin_role",
    ]


async def test_suspend_and_reinstate_an_agent_through_the_api(
    db_harness: Callable[..., Any],
) -> None:
    h = await db_harness()
    async with running(h):
        await h.check_cards()
        hdr = admin_headers(h)
        bad = await h.gw.post("/admin/v1/suspensions", json={"kind": "agent"}, headers=hdr)
        assert bad.status_code == 400  # a reason is required
        unknown = await h.gw.post(
            "/admin/v1/suspensions",
            json={"kind": "agent", "target": "nope", "reason": "x"},
            headers=hdr,
        )
        assert unknown.status_code == 404
        resp = await h.gw.post(
            "/admin/v1/suspensions",
            json={"kind": "agent", "target": "echo", "reason": "incident 7"},
            headers=hdr,
        )
        assert resp.status_code == 201, resp.text
        sid = resp.json()["id"]
        assert await _send(h) == 404  # answers like an unknown agent (REG-002)
        assert await _send(h, "legacy") == 200
        denial = [e for e in h.audit.events if e.event == "access.denied"][-1]
        assert (denial.policy_id, denial.alias) == ("a2agw.suspended", "echo")
        listed = await h.gw.get("/agents", headers=h.headers())
        assert [a["alias"] for a in listed.json()["agents"]] == ["legacy"]

        gone = await h.gw.delete(f"/admin/v1/suspensions/{sid}", headers=hdr)
        assert gone.status_code == 200 and gone.json()["lifted_by"] == "caller:caller-c"
        assert await _send(h) == 200
        assert (await h.gw.delete(f"/admin/v1/suspensions/{sid}", headers=hdr)).status_code == 404

        changes = (await h.gw.get("/admin/v1/changes?limit=2", headers=hdr)).json()
        assert [c["action"] for c in changes] == ["agent.reinstate", "agent.suspend"]
        assert {c["actor"] for c in changes} == {"caller:caller-c"}
        assert (await h.gw.get("/admin/v1/changes?limit=0", headers=hdr)).status_code == 400


async def test_suspended_caller_is_refused_everywhere(db_harness: Callable[..., Any]) -> None:
    h = await db_harness()
    async with running(h):
        resp = await h.gw.post(
            "/admin/v1/suspensions",
            json={"kind": "caller", "target": "caller-a", "reason": "leaked secret"},
            headers=admin_headers(h),
        )
        assert resp.status_code == 201
        assert await _send(h, "echo", "caller-a") == 404
        assert await _send(h, "legacy", "caller-a") == 404
        assert await _send(h, "echo", "caller-b") == 200


async def test_merged_change_takes_effect_through_apply(
    db_harness: Callable[..., Any], tmp_path: Path
) -> None:
    h = await db_harness()
    async with running(h):
        assert await _send(h, "echo", "caller-b") == 200
        # The pull request that removes caller-b is merged into the gateway's registry/.
        _edit(tmp_path / "registry" / "agents" / "echo.yaml", allowed_callers=["caller-a"])
        hdr = admin_headers(h)
        dry = await h.gw.post("/admin/v1/manifests/apply", json={"dry_run": True}, headers=hdr)
        assert dry.json() == {"dry_run": True, "changes": ["agent echo: updated"]}
        assert await _send(h, "echo", "caller-b") == 200  # dry run changed nothing
        applied = await h.gw.post("/admin/v1/manifests/apply", headers=hdr)
        assert applied.json()["changes"] == ["agent echo: updated"]
        assert await _send(h, "echo", "caller-b") == 404
        assert await _send(h, "echo", "caller-a") == 200
        again = await h.gw.post("/admin/v1/manifests/apply", headers=hdr)
        assert again.json()["changes"] == []


async def test_other_replicas_pick_up_changes_on_their_next_poll(
    db_harness: Callable[..., Any],
) -> None:
    a = await db_harness()
    b = await db_harness()
    async with running(a), running(b):
        resp = await a.gw.post(
            "/admin/v1/suspensions",
            json={"kind": "agent", "target": "echo", "reason": "incident 9"},
            headers=admin_headers(a),
        )
        assert resp.status_code == 201
        assert await _send(a) == 404  # the replica that served the request: at once
        assert await _send(b) == 200  # the other one: not yet
        assert await b.app.state.registry_sync.refresh() is True  # its next poll
        assert await _send(b) == 404
        assert await b.app.state.registry_sync.refresh() is False  # nothing new


def test_cli_apply_suspend_reinstate(
    registry_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    import json

    from a2agw.cli import main

    monkeypatch.setenv("A2AGW_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'cli.db'}")
    monkeypatch.setenv("A2AGW_REGISTRY_DIR", str(registry_dir))
    assert main(["db", "upgrade"]) == 0
    assert main(["manifest", "apply", "--dry-run"]) == 0
    assert "(dry run: nothing written)" in capsys.readouterr().out
    assert main(["manifest", "apply"]) == 0
    assert "agent echo: created (approved)" in capsys.readouterr().out
    assert main(["manifest", "apply"]) == 0
    assert capsys.readouterr().out.strip() == "no changes"

    assert main(["suspend", "agent", "nope", "--reason", "x"]) == 1
    assert main(["suspend", "agent", "echo", "--reason", "incident 3"]) == 0
    row = json.loads(capsys.readouterr().out)
    assert row["actor"].startswith("cli:") and row["target"] == "echo"
    assert main(["suspensions"]) == 0
    assert len(json.loads(capsys.readouterr().out)) == 1
    assert main(["reinstate", str(row["id"])]) == 0
    capsys.readouterr()
    assert main(["changes", "--limit", "2"]) == 0
    assert [c["action"] for c in json.loads(capsys.readouterr().out)] == [
        "agent.reinstate",
        "agent.suspend",
    ]


async def test_migrate_on_start_builds_an_empty_database(
    harness: Callable[..., Any], tmp_path: Path
) -> None:
    """The Azure lab starts from an empty database (A2AGW_DATABASE_MIGRATE_ON_START)."""
    h = await harness(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'fresh.db'}",
        registry_dir=tmp_path / "registry",
        settings_extra={"database_migrate_on_start": True},
    )
    async with running(h):
        assert await _send(h) == 200


# --- protected agents ---------------------------------------------------------------------


@pytest.mark.req("GRT-002")
async def test_a_protected_section_survives_the_database(
    db_harness: Callable[..., Any], tmp_path: Path
) -> None:
    """Lost on the way through the database, the section would switch the check off."""
    h = await db_harness()
    rule = {
        "action": "refund.create",
        "audience": "billing",
        "max_amount_minor": 100,
        "currencies": ["USD"],
    }
    _edit(tmp_path / "registry" / "agents" / "echo.yaml", protected=rule)
    async with running(h):
        resp = await h.gw.post(
            "/agents/echo",
            json={"jsonrpc": "2.0", "id": "1", "method": "SendMessage", "params": msg_v10("hi")},
            headers=h.headers("caller-a"),
        )
    assert "authorization_denied" in resp.json()["error"]["message"]
