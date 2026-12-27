"""Verified cards in the registry, enriched listing and background checks (REG-005, REG-009)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from a2a.server.request_handlers.response_helpers import agent_card_to_dict
from a2a.types import AgentSkill
from echo_agent import create_agent_app, make_card
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from a2agw.app import create_app
from a2agw.audit.events import MemorySink
from a2agw.config import Settings
from a2agw.registry.cards import card_pin
from a2agw.registry.manifests import AgentManifest, CallerManifest, Credential, Registry
from a2agw.registry.verify import card_binding, card_entry, judge_card
from a2agw.store import cards as card_store
from a2agw.store import models as m
from a2agw.store import registry as store
from a2agw.store.db import sessionmaker, transaction
from tests.conftest import (
    AUDIENCE,
    CHAIN_KEY,
    CLIENT_IDS,
    GATEWAY,
    ISSUER,
    Keys,
    agent_doc,
    msg_v10,
    write_yaml,
)
from tests.test_card_signatures import Owner

pytestmark = pytest.mark.req("REG-009")

ALIASES = ("alpha", "beta", "gamma")
WELL_KNOWN = "/.well-known/agent-card.json"
SECRET = "downstream-secret-for-alpha"


def a_card(alias: str, *, skill: str = "lookup") -> dict[str, Any]:
    card = make_card(f"http://{alias}.internal/")
    card.name = f"{alias} as the card says"
    card.description = f"Agent {alias}. Docs: http://{alias}.internal/docs and https://docs.test/x"
    del card.skills[:]
    card.skills.append(
        AgentSkill(id=skill, name=skill.title(), description=f"{skill} things", tags=[alias, "t"])
    )
    return agent_card_to_dict(card)


class FakeAgent(httpx.AsyncBaseTransport):
    """Serves whatever ``card`` holds, or fails as ``mode`` says; messages go to the echo app."""

    def __init__(self, alias: str) -> None:
        self.card: Any = a_card(alias)
        self.mode = "up"
        self.requests: list[str] = []
        self.gate: anyio.Event | None = None
        """Set: the card answer, already decided, is held back until the event."""
        self.asked = anyio.Event()
        self._echo = httpx.ASGITransport(app=create_agent_app(f"http://{alias}.internal/"))

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(f"{request.method} {request.url.path}")
        if not request.url.path.endswith(WELL_KNOWN):
            return await self._echo.handle_async_request(request)
        card, mode = self.card, self.mode
        self.asked.set()
        if self.gate is not None:
            await self.gate.wait()
        if mode == "hang":
            await anyio.sleep(60)
        if mode == "refused":
            raise httpx.ConnectError("refused")
        if mode == "http_503":
            return httpx.Response(503, text="starting", request=request)
        if mode == "html":
            return httpx.Response(200, text="<html>", request=request)
        return httpx.Response(200, content=json.dumps(card), request=request)


@dataclass
class World:
    keys: Keys
    root: Path
    url: str | None
    agents: dict[str, FakeAgent]
    manifests: dict[str, AgentManifest]
    clock: list[Any] = field(default_factory=lambda: [m.utcnow() + timedelta(days=1)])
    """Time of the checks. Ahead of the real time that an apply records, so always due."""

    def write(self) -> None:
        for man in self.manifests.values():
            doc = agent_doc(man)
            if man.card_keys:
                doc["card_keys"] = [json.loads(k.jwk) for k in man.card_keys]
            write_yaml(self.root / "agents" / f"{man.alias}.yaml", doc)
        for name in CLIENT_IDS:
            env = f"TEST_{name.upper().replace('-', '_')}_ID"
            write_yaml(self.root / "callers" / f"{name}.yaml", {"name": name, "client_id_env": env})

    def edit(self, alias: str, **changes: Any) -> None:
        """A merged pull request changes a manifest."""
        self.manifests[alias] = replace(self.manifests[alias], **changes)
        self.write()

    def later(self, seconds: float) -> None:
        self.clock[0] += timedelta(seconds=seconds)

    def gateway(self, **settings: Any) -> Gw:
        audit = MemorySink()

        async def jwks() -> dict[str, Any]:
            return self.keys.jwks

        callers = {
            n: CallerManifest(n, f"TEST_{n.upper().replace('-', '_')}_ID") for n in CLIENT_IDS
        }
        app = create_app(
            Settings(
                public_url=GATEWAY,
                issuer=ISSUER,
                audiences=[AUDIENCE],
                database_url=self.url,
                registry_dir=self.root,
                registry_refresh_seconds=3600,
                audit_chain=False,
                chain_keys=[SecretStr(CHAIN_KEY)],
                **{"card_check_enabled": False, "card_check_timeout_seconds": 0.3, **settings},
            ),
            registry=None if self.url else Registry(dict(self.manifests), callers),
            http_factory=lambda man: httpx.AsyncClient(transport=self.agents[man.alias]),
            jwks=jwks,
            audit=audit,
        )
        cards = app.state.card_checker._cards
        if self.url:
            cards._clock = lambda: self.clock[0]
        else:
            cards.clock = lambda: self.clock[0]
        # Calls find a changed card too, as in a gateway that checks in the background.
        app.state.gateway.catalog.on_rejected = app.state.card_checker.report
        return Gw(self, app, audit)


@dataclass
class Gw:
    world: World
    app: Any
    audit: MemorySink

    @property
    def catalog(self) -> Any:
        return self.app.state.gateway.catalog

    def headers(self, caller: str = "caller-a", **claims: Any) -> dict[str, str]:
        token = self.world.keys.token(CLIENT_IDS[caller], **claims)
        return {"Authorization": f"Bearer {token}", "A2A-Version": "1.0"}

    async def request(self, method: str, path: str, caller: str = "caller-a", **kw: Any) -> Any:
        transport = httpx.ASGITransport(app=self.app)
        headers = self.headers(caller, **kw.pop("claims", {}))
        async with httpx.AsyncClient(transport=transport, base_url=GATEWAY) as c:
            return await c.request(method, path, headers=headers, **kw)

    async def listed(self, caller: str = "caller-a") -> list[str]:
        resp = await self.request("GET", "/agents", caller)
        assert resp.status_code == 200
        return [a["alias"] for a in resp.json()["agents"]]

    async def call(self, alias: str) -> int:
        body = {"jsonrpc": "2.0", "id": "1", "method": "SendMessage", "params": msg_v10("hi")}
        return (await self.request("POST", f"/agents/{alias}", json=body)).status_code

    async def check(self) -> dict[str, str]:
        done = await self.app.state.card_checker.run_once()
        return {alias: c.reason or c.outcome for alias, c in done.items()}

    async def poll(self) -> None:
        await self.app.state.registry_sync.refresh()

    def events(self) -> list[tuple[str, str | None]]:
        return [(e.event, e.alias) for e in self.audit.events if e.event.startswith("registry.")]


@asynccontextmanager
async def running(gw: Gw) -> AsyncIterator[Gw]:
    async with gw.app.router.lifespan_context(gw.app):
        yield gw


def make_world(keys: Keys, tmp_path: Path, url: str | None) -> World:
    agents = {alias: FakeAgent(alias) for alias in ALIASES}
    manifests = {
        alias: AgentManifest(
            alias=alias,
            name=f"{alias} in the registry",
            owner="test",
            state="approved",
            endpoint=f"http://{alias}.internal/",
            card_url=f"http://{alias}.internal{WELL_KNOWN}",
            card_sha256=card_pin(agents[alias].card),
            allowed_callers=frozenset({"caller-a"} | ({"caller-b"} if alias == "beta" else set())),
            allowed_roles=frozenset(),
            credential=Credential("bearer_env", "ALPHA_TOKEN")
            if alias == "alpha"
            else Credential("none"),
        )
        for alias in ALIASES
    }
    world = World(keys, tmp_path / "registry", url, agents, manifests)
    world.write()
    return world


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, cid in CLIENT_IDS.items():
        monkeypatch.setenv(f"TEST_{name.upper().replace('-', '_')}_ID", cid)
    monkeypatch.setenv("ALPHA_TOKEN", SECRET)


@pytest.fixture
def world(env: None, keys: Keys, tmp_path: Path, sql_engine: AsyncEngine) -> World:
    return make_world(keys, tmp_path, sql_engine.url.render_as_string(hide_password=False))


@pytest.fixture
def local(env: None, keys: Keys, tmp_path: Path) -> World:
    """No database: the local demo."""
    return make_world(keys, tmp_path, None)


async def rows(engine: AsyncEngine, model: Any) -> list[Any]:
    async with sessionmaker(engine)() as s:
        return list(await s.scalars(select(model).order_by(*model.__table__.primary_key)))


async def state_of(engine: AsyncEngine, alias: str) -> m.AgentCardState:
    return next(s for s in await rows(engine, m.AgentCardState) if s.alias == alias)


# --- discovery --------------------------------------------------------------------------


@pytest.mark.req("REG-005")
@pytest.mark.parametrize("database", [True, False])
async def test_one_request_compares_three_agents_without_asking_them(
    world: World, local: World, database: bool
) -> None:
    w = world if database else local
    async with running(w.gateway()) as gw:
        assert await gw.listed() == []  # nothing is verified yet
        assert await gw.check() == dict.fromkeys(ALIASES, "verified")
        for agent in w.agents.values():
            agent.requests.clear()
            agent.mode = "refused"  # scaled to zero: the list does not need them
        resp = await gw.request("GET", "/agents")
        assert all(a.requests == [] for a in w.agents.values())
        body = resp.json()
        assert list(body) == ["agents"]
        assert [a["alias"] for a in body["agents"]] == list(ALIASES)
        assert body["agents"][0] == {
            "alias": "alpha",
            "name": "alpha in the registry",
            "card_url": f"{GATEWAY}/agents/alpha{WELL_KNOWN}",
            "description": "Agent alpha. Docs: [internal address] and https://docs.test/x",
            "skills": [
                {
                    "id": "lookup",
                    "name": "Lookup",
                    "description": "lookup things",
                    "tags": ["alpha", "t"],
                }
            ],
        }
        assert ".internal" not in resp.text and SECRET not in resp.text


@pytest.mark.req("REG-005")
async def test_listing_asks_no_database(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async with running(world.gateway()) as gw:
        await gw.check()

        def no_session(*_a: Any, **_k: Any) -> Any:
            raise AssertionError("the listing opened a database session")

        monkeypatch.setattr("sqlalchemy.ext.asyncio.AsyncSession.execute", no_session)
        monkeypatch.setattr("sqlalchemy.ext.asyncio.AsyncSession.scalars", no_session)
        assert await gw.listed() == list(ALIASES)


@pytest.mark.req("AUZ-001")
async def test_listing_follows_access_and_kill_switch(world: World) -> None:
    async with running(world.gateway()) as gw:
        await gw.check()
        assert await gw.listed("caller-a") == list(ALIASES)
        assert await gw.listed("caller-b") == ["beta"]
        assert await gw.listed("caller-c") == []
        admin = {"claims": {"roles": ["A2a.Admin"]}}
        for kind, target in (("agent", "beta"), ("caller", "caller-a")):
            resp = await gw.request(
                "POST",
                "/admin/v1/suspensions",
                "caller-c",
                json={"kind": kind, "target": target, "reason": "test"},
                **admin,
            )
            assert resp.status_code == 201
            assert await gw.listed("caller-b") == []
            assert await gw.listed("caller-a") == (["alpha", "gamma"] if kind == "agent" else [])
        # The kill switch also stops the checks: a suspended agent is not contacted.
        world.agents["beta"].requests.clear()
        world.later(7200)
        assert set(await gw.check()) == {"alpha", "gamma"}
        assert world.agents["beta"].requests == []


async def test_discovery_does_not_authorize_calls(world: World) -> None:
    async with running(world.gateway()) as gw:
        await gw.check()
        assert await gw.call("alpha") == 200
        gw.catalog.registry.agents["alpha"] = replace(
            gw.catalog.registry.agents["alpha"], allowed_callers=frozenset()
        )
        await gw.app.state.gateway.reload_policy_data()
        assert await gw.call("alpha") == 404


# --- registration, backfill, repeated apply -----------------------------------------------


async def test_registration_stores_the_verified_card(world: World, sql_engine: AsyncEngine) -> None:
    async with running(world.gateway()) as gw:
        await gw.check()
        assert ("registry.card_verified", "alpha") in gw.events()
    snapshots = await rows(sql_engine, m.AgentCardSnapshot)
    assert sorted(s.alias for s in snapshots) == list(ALIASES)
    alpha = next(s for s in snapshots if s.alias == "alpha")
    agent = next(a for a in await rows(sql_engine, m.RegistryAgent) if a.alias == "alpha")
    assert alpha.card == world.agents["alpha"].card  # the full original card
    assert alpha.card_sha256 == world.manifests["alpha"].card_sha256
    assert (alpha.manifest_hash, alpha.manifest_revision) == (agent.manifest_hash, 1)
    audit = [a for a in await rows(sql_engine, m.AdminAudit) if a.action == "card.verified"]
    assert {a.actor for a in audit} == {"system:card-check"} and len(audit) == 3


async def test_backfill_and_restart(world: World, sql_engine: AsyncEngine) -> None:
    async with running(world.gateway()):
        pass
    # As migration 0006 leaves a registry that was applied before it: agents, no card state.
    async with sql_engine.begin() as conn:
        await conn.execute(text("DELETE FROM agent_card_state"))
    async with running(world.gateway(registry_apply_on_start=False)) as gw:
        assert await gw.call("beta") == 200  # calls keep working: they check the card themselves
        assert await gw.listed() == []
        assert await gw.check() == dict.fromkeys(ALIASES, "verified")
        assert await gw.listed() == list(ALIASES)
        assert await gw.check() == {}
    generation = (await rows(sql_engine, m.RegistryState))[0].generation
    for agent in world.agents.values():
        agent.requests.clear()
    async with running(world.gateway()) as gw:  # a restart serves what is stored
        assert await gw.listed() == list(ALIASES)
        assert await gw.check() == {}
    assert all(a.requests == [] for a in world.agents.values())
    assert (await rows(sql_engine, m.RegistryState))[0].generation == generation
    assert len(await rows(sql_engine, m.AgentCardSnapshot)) == 3


async def test_repeated_apply_and_access_changes_keep_the_card(
    world: World, sql_engine: AsyncEngine
) -> None:
    async with running(world.gateway()) as gw:
        await gw.check()
        audit_rows = len(await rows(sql_engine, m.AdminAudit))
        async with transaction(sessionmaker(sql_engine)) as s:
            assert (await store.apply_all(s, world.root, actor="t")).changes == []
        assert len(await rows(sql_engine, m.AdminAudit)) == audit_rows

        world.edit("alpha", allowed_callers=frozenset({"caller-c"}))
        async with transaction(sessionmaker(sql_engine)) as s:
            assert (await store.apply_all(s, world.root, actor="t")).changes == [
                "agent alpha: updated"
            ]
        await gw.poll()
        assert await gw.listed("caller-c") == ["alpha"]  # at once, without a new check
        assert await gw.check() == {}
    state = await state_of(sql_engine, "alpha")
    assert (state.status, state.manifest_revision) == ("verified", 2)
    assert len(await rows(sql_engine, m.AgentCardSnapshot)) == 3


async def test_dry_run_writes_no_card_state(world: World, sql_engine: AsyncEngine) -> None:
    async with sessionmaker(sql_engine)() as s, s.begin():
        await store.apply_all(s, world.root, actor="t")
        await s.rollback()
    assert await rows(sql_engine, m.AgentCardState) == []


# --- drift ------------------------------------------------------------------------------


async def test_idle_drift_blocks_every_replica_and_recovers(
    world: World, sql_engine: AsyncEngine
) -> None:
    async with running(world.gateway()) as a, running(world.gateway()) as b:
        await a.check()
        await b.poll()
        assert await b.call("alpha") == 200  # b holds a resolved agent, good for card_ttl
        original = world.agents["alpha"].card
        world.agents["alpha"].card = a_card("alpha", skill="transfer")
        assert await a.check() == {}  # not due yet
        world.later(3601)
        assert (await a.check())["alpha"] == "pin_mismatch"  # no caller was involved
        assert await a.listed() == ["beta", "gamma"]
        assert await a.call("alpha") == 503
        await b.poll()
        assert await b.listed() == ["beta", "gamma"]
        assert await b.call("alpha") == 503  # its cached agent is gone
        assert (await b.request("GET", f"/agents/alpha{WELL_KNOWN}")).status_code == 503
        assert b.audit.events[-1].reason == "pin_mismatch"

        state = await state_of(sql_engine, "alpha")
        assert (state.status, state.reason) == ("blocked", "pin_mismatch")
        assert state.candidate == world.agents["alpha"].card
        last = (await rows(sql_engine, m.AdminAudit))[-1]
        assert last.action == "card.blocked"
        assert last.after["changes"] == {
            "fields": ["skills"],
            "skills_added": ["transfer"],
            "skills_removed": ["lookup"],
            "skills_changed": [],
        }
        snapshot = next(
            s for s in await rows(sql_engine, m.AgentCardSnapshot) if s.id == state.snapshot_id
        )
        assert snapshot.card == original  # the approved card is kept

        # The same drift again: no new audit row, no new generation.
        audit_rows = len(await rows(sql_engine, m.AdminAudit))
        world.later(31)
        assert await a.check() == {"alpha": "pin_mismatch"}
        assert len(await rows(sql_engine, m.AdminAudit)) == audit_rows

        world.agents["alpha"].card = original
        assert await a.check() == {}
        world.later(61)  # backed off: 30 s, then 1 min
        assert await a.check() == {"alpha": "verified"}
        assert await a.listed() == list(ALIASES)
        assert await a.call("alpha") == 200
        await b.poll()
        assert await b.call("alpha") == 200
    assert (await rows(sql_engine, m.AdminAudit))[-1].action == "card.restored"
    assert len(await rows(sql_engine, m.AgentCardSnapshot)) == 3


async def test_a_call_that_finds_drift_blocks_the_other_replicas(world: World) -> None:
    async with running(world.gateway(card_ttl_seconds=0)) as a, running(world.gateway()) as b:
        await a.check()
        await b.poll()
        assert await b.call("alpha") == 200
        world.agents["alpha"].card = a_card("alpha", skill="transfer")
        assert await a.call("alpha") == 503
        await b.poll()
        assert await b.call("alpha") == 503
        assert await b.listed() == ["beta", "gamma"]
        # Reported once, by the call.
        assert a.events().count(("registry.pin_mismatch", "alpha")) == 1


@pytest.mark.req("REG-008")
@pytest.mark.parametrize("database", [True, False])
async def test_removed_signature_blocks_although_the_pin_matches(
    world: World, local: World, database: bool
) -> None:
    w = world if database else local
    owner = Owner()
    signed = agent_card_to_dict(owner.sign(make_card("http://alpha.internal/")))
    w.agents["alpha"].card = signed
    w.edit("alpha", card_sha256=card_pin(signed), card_keys=(owner.key,))
    async with running(w.gateway()) as gw:
        assert (await gw.check())["alpha"] == "verified"
        unsigned = {k: v for k, v in signed.items() if k != "signatures"}
        assert card_pin(unsigned) == card_pin(signed)
        w.agents["alpha"].card = unsigned
        w.later(3601)
        assert (await gw.check())["alpha"] == "signature_missing"
        assert await gw.listed() == ["beta", "gamma"]
        assert await gw.call("alpha") == 503
        assert ("registry.signature_rejected", "alpha") in gw.events()
        w.agents["alpha"].card = agent_card_to_dict(
            Owner().sign(make_card("http://alpha.internal/"))
        )
        w.later(31)
        assert await gw.check() == {"alpha": "signature_invalid"}  # a stranger, same kid
        w.agents["alpha"].card = signed
        w.later(31)
        assert await gw.check() == {"alpha": "verified"}
        assert await gw.listed() == list(ALIASES)


# --- outages ------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["http_503", "refused", "hang", "html"])
async def test_an_outage_is_not_drift(world: World, sql_engine: AsyncEngine, mode: str) -> None:
    async with running(world.gateway()) as gw:
        await gw.check()
        verified_at = (await state_of(sql_engine, "alpha")).verified_at
        world.agents["alpha"].mode = mode
        world.later(3601)
        assert (await gw.check())["alpha"] == "card_unavailable"
        state = await state_of(sql_engine, "alpha")
        assert (state.status, state.failures) == ("verified", 1)
        assert state.verified_at == verified_at  # how fresh the card is stays visible
        assert state.last_error == {
            "hang": "timeout",
            "refused": "connect",
            "html": "not_json",
        }.get(mode, mode)
        assert await gw.listed() == list(ALIASES)
        if mode != "hang":
            assert await gw.call("alpha") == 503  # a call still checks the card itself
        world.agents["alpha"].mode = "up"
        assert await gw.check() == {}  # waits for the retry time
        world.later(31)
        assert await gw.check() == {"alpha": "verified"}
        assert (await state_of(sql_engine, "alpha")).last_error is None


async def test_an_outage_does_not_lift_a_block(world: World, sql_engine: AsyncEngine) -> None:
    async with running(world.gateway()) as gw:
        await gw.check()
        world.agents["alpha"].card = a_card("alpha", skill="transfer")
        world.later(3601)
        await gw.check()
        world.agents["alpha"].mode = "http_503"
        world.later(31)
        assert await gw.check() == {"alpha": "card_unavailable"}
        assert (await state_of(sql_engine, "alpha")).status == "blocked"
        assert await gw.listed() == ["beta", "gamma"]


def test_backoff_doubles_up_to_the_maximum() -> None:
    schedule = card_store.Schedule(retry_min_seconds=30, retry_max_seconds=900)
    assert [schedule.retry(n) for n in (1, 2, 3, 6, 1000)] == [30, 60, 120, 900, 900]


async def test_revalidation_can_be_switched_off(world: World) -> None:
    async with running(world.gateway(card_revalidate_seconds=0)) as gw:
        assert len(await gw.check()) == 3  # new agents are checked all the same
        world.later(10**6)
        assert await gw.check() == {}


async def test_missing_credential_is_not_drift(
    world: World, sql_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ALPHA_TOKEN")
    async with running(world.gateway()) as gw:
        assert (await gw.check())["alpha"] == "credential_missing"
        assert (await state_of(sql_engine, "alpha")).status == "pending"
        assert await gw.listed() == ["beta", "gamma"]


# --- approval and stale results -------------------------------------------------------------


async def test_approved_update_restores_with_the_new_card(
    world: World, sql_engine: AsyncEngine
) -> None:
    async with running(world.gateway()) as gw:
        await gw.check()
        new = a_card("alpha", skill="transfer")
        world.agents["alpha"].card = new
        world.later(3601)
        await gw.check()
        assert "alpha" not in await gw.listed()

        world.edit("alpha", card_sha256=card_pin(new))  # the owner approves the new card
        admin = {"claims": {"roles": ["A2a.Admin"]}}
        resp = await gw.request("POST", "/admin/v1/manifests/apply", "caller-c", **admin)
        assert resp.json()["changes"] == ["agent alpha: updated"]
        assert await gw.check() == {"alpha": "verified"}
        body = (await gw.request("GET", "/agents")).json()["agents"][0]
        assert [s["id"] for s in body["skills"]] == ["transfer"]
        assert await gw.call("alpha") == 200

        detail = (
            await gw.request("GET", "/admin/v1/agents/alpha/card", "caller-c", **admin)
        ).json()
        assert detail["status"] == "verified" and detail["candidate"] is None
        assert [h["manifest_revision"] for h in detail["history"]] == [2, 1]
        listed = (await gw.request("GET", "/admin/v1/agents", "caller-c", **admin)).json()
        assert listed["agents"][0]["card"]["status"] == "verified"
        refused = await gw.request("GET", "/admin/v1/agents/alpha/card", "caller-c")
        assert refused.status_code == 403


async def test_result_for_an_older_manifest_is_dropped(
    world: World, sql_engine: AsyncEngine
) -> None:
    """The pin changes while the old card is on its way: it must not be published."""
    async with running(world.gateway(card_check_timeout_seconds=20)) as gw:
        alpha = world.agents["alpha"]
        new = a_card("alpha", skill="transfer")
        alpha.gate = anyio.Event()
        async with anyio.create_task_group() as tg:
            tg.start_soon(gw.check)
            await alpha.asked.wait()
            world.edit("alpha", card_sha256=card_pin(new))
            # No lock is held during the fetch, so the apply goes through.
            with anyio.fail_after(5):
                async with transaction(sessionmaker(sql_engine)) as s:
                    await store.apply_all(s, world.root, actor="t", lock=True)
            alpha.card = new
            alpha.gate.set()
        # The old answer was dropped and the same round checked the new manifest.
        assert alpha.requests == [f"GET {WELL_KNOWN}"] * 2
        assert (await state_of(sql_engine, "alpha")).status == "verified"
        snapshots = [s for s in await rows(sql_engine, m.AgentCardSnapshot) if s.alias == "alpha"]
        assert [s.card_sha256 for s in snapshots] == [card_pin(new)]


async def test_slow_good_answer_does_not_undo_a_newer_block(
    world: World, sql_engine: AsyncEngine
) -> None:
    async with (
        running(world.gateway(card_check_timeout_seconds=20)) as a,
        running(world.gateway(card_ttl_seconds=0)) as b,
    ):
        await a.check()
        await b.poll()
        world.later(3601)
        alpha = world.agents["alpha"]
        alpha.gate, alpha.asked = anyio.Event(), anyio.Event()
        async with anyio.create_task_group() as tg:
            tg.start_soon(a.check)  # the agent answers with the good card, slowly
            await alpha.asked.wait()
            gate, alpha.gate = alpha.gate, None
            alpha.card = a_card("alpha", skill="transfer")
            assert await b.call("alpha") == 503
            gate.set()
        assert (await state_of(sql_engine, "alpha")).status == "blocked"


async def test_one_replica_checks_an_agent_at_a_time(world: World) -> None:
    async with running(world.gateway()) as a, running(world.gateway()) as b:
        done: list[dict[str, str]] = []

        async def check(gw: Gw) -> None:
            done.append(await gw.check())

        for agent in world.agents.values():
            agent.gate = anyio.Event()
        async with anyio.create_task_group() as tg:
            tg.start_soon(check, a)
            for agent in world.agents.values():
                await agent.asked.wait()
            await check(b)
            assert done == [{}]  # all three are leased by the other replica
            for agent in world.agents.values():
                assert agent.gate is not None
                agent.gate.set()
        assert all(len(agent.requests) == 1 for agent in world.agents.values())
        # A replica that dies during a check: its lease ends and another one takes over.
        for agent in world.agents.values():
            agent.gate = None
        world.later(3601)
        claims = await a.app.state.card_checker._cards.claim(
            due_by=world.clock[0], limit=10, lease_seconds=60
        )
        assert len(claims) == 3
        assert await b.check() == {}
        world.later(61)
        assert len(await b.check()) == 3


async def test_registry_change_during_a_call_leaves_no_old_agent_behind(world: World) -> None:
    async with running(world.gateway()) as gw:
        alpha = world.agents["alpha"]
        alpha.gate = anyio.Event()
        status: list[int] = []

        async def call() -> None:
            status.append(await gw.call("alpha"))

        async with anyio.create_task_group() as tg:
            tg.start_soon(call)
            await alpha.asked.wait()
            registry = gw.catalog.registry
            changed = replace(registry.agents["alpha"], card_sha256="0" * 64)
            gw.catalog.replace_registry(
                replace(registry, agents={**registry.agents, "alpha": changed})
            )
            alpha.gate.set()
        assert status == [503]
        assert "alpha" not in gw.catalog._agents


async def test_entry_for_another_manifest_is_not_used(
    world: World, sql_engine: AsyncEngine
) -> None:
    """An older gateway version can write a manifest without touching the card state."""
    async with running(world.gateway()) as gw:
        await gw.check()
        async with transaction(sessionmaker(sql_engine)) as s:
            row = await s.get(m.RegistryAgent, "alpha")
            assert row is not None
            row.manifest = {**row.manifest, "card_sha256": "0" * 64}
            row.manifest_hash = store.manifest_hash(row.manifest)
        await gw.app.state.registry_sync.refresh(force=True)
        assert await gw.listed() == ["beta", "gamma"]


# --- background task, CLI, migration --------------------------------------------------------


async def test_the_background_task_needs_no_traffic(world: World) -> None:
    async with running(world.gateway(card_check_enabled=True, card_check_poll_seconds=0.02)) as gw:
        with anyio.fail_after(10):
            while await gw.listed() != list(ALIASES):  # noqa: ASYNC110
                await anyio.sleep(0.02)
            world.agents["beta"].card = a_card("beta", skill="transfer")
            world.later(3601)
            while await gw.listed() != ["alpha", "gamma"]:  # noqa: ASYNC110
                await anyio.sleep(0.02)


async def test_checks_run_side_by_side_up_to_the_limit(world: World) -> None:
    async with running(world.gateway(card_check_concurrency=2)) as gw:
        for agent in world.agents.values():
            agent.gate = anyio.Event()
        async with anyio.create_task_group() as tg:
            tg.start_soon(gw.check)
            await world.agents["alpha"].asked.wait()
            await world.agents["beta"].asked.wait()
            await anyio.sleep(0.05)
            assert world.agents["gamma"].requests == []
            for agent in world.agents.values():
                assert agent.gate is not None
                agent.gate.set()
        assert await gw.listed() == list(ALIASES)


def test_cli_checks_and_shows_cards(
    env: None, keys: Keys, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    from a2agw.cli import main

    w = make_world(keys, tmp_path, None)
    monkeypatch.setenv("A2AGW_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'cli.db'}")
    monkeypatch.setenv("A2AGW_REGISTRY_DIR", str(w.root))
    monkeypatch.setattr(
        "a2agw.dataplane.downstream.default_http_client_factory",
        lambda *_a: lambda man: httpx.AsyncClient(transport=w.agents[man.alias]),
    )
    assert main(["db", "upgrade"]) == 0
    assert main(["manifest", "apply"]) == 0
    capsys.readouterr()
    assert main(["cards", "status"]) == 0
    assert json.loads(capsys.readouterr().out)["alpha"]["status"] == "pending"
    assert main(["cards", "check"]) == 0
    assert json.loads(capsys.readouterr().out)["alpha"]["status"] == "verified"
    w.agents["alpha"].card = a_card("alpha", skill="transfer")
    assert main(["cards", "check"]) == 0  # verified a moment ago: not due
    assert main(["cards", "check", "--all"]) == 1
    capsys.readouterr()
    assert main(["cards", "show", "alpha"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["candidate_sha256"] == card_pin(w.agents["alpha"].card)
    assert shown["changes"]["skills_added"] == ["transfer"]
    assert main(["cards", "show", "nope"]) == 1
    assert main(["db", "downgrade", "0005"]) == 0
    assert main(["db", "upgrade"]) == 0


async def test_migration_down_and_up_keeps_the_registry(
    world: World, sql_engine: AsyncEngine
) -> None:
    from a2agw.store.db import downgrade, upgrade

    async with running(world.gateway()) as gw:
        await gw.check()
    await downgrade(sql_engine, "0005")
    await upgrade(sql_engine)
    assert len(await rows(sql_engine, m.RegistryAgent)) == 3
    async with running(world.gateway()) as gw:
        assert len(await gw.check()) == 3
        assert await gw.listed() == list(ALIASES)


async def test_snapshots_are_append_only_on_postgresql(
    world: World, sql_engine: AsyncEngine
) -> None:
    if sql_engine.dialect.name != "postgresql":
        pytest.skip("trigger exists on PostgreSQL only")
    async with running(world.gateway()) as gw:
        await gw.check()
    for statement in (
        "UPDATE agent_card_snapshot SET alias = 'x'",
        "DELETE FROM agent_card_snapshot",
    ):
        with pytest.raises(Exception, match="append-only"):
            async with sql_engine.begin() as conn:
                await conn.execute(text(statement))


# --- judging ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "served",
    [
        ["not", "an", "object"],
        {"name": 1.5},
        {"name": "\ud800"},
        {"name": "nul \x00"},
        {"name": "x", "signatures": [{"protected": "\x00"}]},
    ],
)
def test_cards_that_cannot_be_stored_are_invalid(
    env: None, keys: Keys, tmp_path: Path, served: Any
) -> None:
    manifest = make_world(keys, tmp_path, None).manifests["alpha"]
    check = judge_card(manifest, served)
    assert (check.outcome, check.reason, check.card_json) == ("rejected", "card_invalid", None)


def test_binding_covers_what_decides_about_the_card(env: None, keys: Keys, tmp_path: Path) -> None:
    manifest = make_world(keys, tmp_path, None).manifests["alpha"]
    same = replace(manifest, allowed_callers=frozenset(), state="suspended", name="other")
    assert card_binding(same) == card_binding(manifest)
    for change in (
        {"card_sha256": "0" * 64},
        {"card_url": "http://other/"},
        {"endpoint": "http://other/"},
        {"card_keys": (Owner().key,)},
    ):
        assert card_binding(replace(manifest, **change)) != card_binding(manifest)  # type: ignore[arg-type]


def test_an_approved_card_without_a_usable_interface_is_not_published(
    env: None, keys: Keys, tmp_path: Path
) -> None:
    card = make_card("http://alpha.internal/")
    card.supported_interfaces[0].protocol_binding = "GRPC"
    del card.supported_interfaces[1:]
    served = agent_card_to_dict(card)
    manifest = replace(
        make_world(keys, tmp_path, None).manifests["alpha"], card_sha256=card_pin(served)
    )
    assert judge_card(manifest, served).reason == "card_invalid"


def test_listing_hides_internal_addresses_in_skills(env: None, keys: Keys, tmp_path: Path) -> None:
    manifest = make_world(keys, tmp_path, None).manifests["alpha"]
    card = make_card("http://real-host.internal:8080/")  # the card names another internal host
    card.skills[0].description = "See (http://real-host.internal:8080/x) or HTTP://ALPHA.internal"
    entry = card_entry(manifest, card)
    assert entry.skills[0].description == "See ([internal address]) or [internal address]"
