"""Offline test harness (NFR-TEST-001): gateway and fixture agents in one process over ASGI."""

from __future__ import annotations

import os

# Before any a2a-sdk import, as the gateway's entry points do (src/a2agw/__init__.py).
os.environ.setdefault("OTEL_INSTRUMENTATION_A2A_SDK_ENABLED", "false")

import json
import sys
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
import yaml
from a2a.server.request_handlers.response_helpers import agent_card_to_dict
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from pydantic import SecretStr

from a2agw.app import create_app
from a2agw.audit.events import MemorySink
from a2agw.config import Settings
from a2agw.registry.cards import card_pin
from a2agw.registry.manifests import (
    AgentManifest,
    CallerManifest,
    Credential,
    Registry,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples"))
from echo_agent import HeaderRecorder, create_agent_app, make_card

ISSUER = "https://issuer.test/v2.0"
AUDIENCE = "api://a2agw-test"
KID = "test-1"
GATEWAY = "http://gw.test"
CLIENT_IDS = {"caller-a": "client-a", "caller-b": "client-b", "caller-c": "client-c"}
DOWNSTREAM_TOKEN = "downstream-secret-for-echo"
CHAIN_KEY = "test-delegation-chain-key-0123456789"


@dataclass
class Keys:
    private: rsa.RSAPrivateKey
    jwks: dict[str, Any]

    def token(self, client_id: str, **overrides: Any) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": ISSUER,
            "aud": AUDIENCE,
            "azp": client_id,
            "sub": client_id,
            "iat": now,
            "nbf": now,
            "exp": now + 600,
        }
        claims.update(overrides)
        claims = {k: v for k, v in claims.items() if v is not None}
        return jwt.encode(claims, self.private, algorithm="RS256", headers={"kid": KID})


@pytest.fixture(scope="session")
def keys() -> Keys:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(RSAAlgorithm.to_jwk(private.public_key()))
    jwk.update({"kid": KID, "use": "sig", "alg": "RS256"})
    return Keys(private=private, jwks={"keys": [jwk]})


@pytest.fixture(autouse=True)
def model_gateway_between(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path_factory: Any
) -> None:
    """``A2AGW_TEST_MODEL_GATEWAY=1``: the agents ask their model through the Model Gateway."""
    if os.environ.get("A2AGW_TEST_MODEL_GATEWAY") == "1":
        from tests.model_path import put_between

        root = tmp_path_factory.mktemp("model-registry")
        put_between(monkeypatch, root, request.getfixturevalue("keys"))


@dataclass
class Harness:
    gw: httpx.AsyncClient
    keys: Keys
    audit: MemorySink
    agents: dict[str, HeaderRecorder]
    registry: Registry
    app: Any = None
    cards: dict[str, dict[str, Any]] = field(default_factory=dict)

    def headers(self, caller: str = "caller-a", version: str | None = "1.0") -> dict[str, str]:
        h = {"Authorization": f"Bearer {self.keys.token(CLIENT_IDS[caller])}"}
        if version:
            h["A2A-Version"] = version
        return h

    async def check_cards(self) -> dict[str, str]:
        """One round of background card checks (REG-009): ``{alias: outcome}``."""
        done = await self.app.state.card_checker.run_once()
        return {alias: check.outcome for alias, check in done.items()}

    async def rpc(
        self,
        alias: str,
        method: str,
        params: dict[str, Any],
        *,
        caller: str = "caller-a",
        version: str | None = "1.0",
    ) -> dict[str, Any]:
        resp = await self.gw.post(
            f"/agents/{alias}",
            json={"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": method, "params": params},
            headers=self.headers(caller, version),
        )
        assert resp.status_code == 200, resp.text
        return resp.json()

    async def stream(
        self,
        alias: str,
        method: str,
        params: dict[str, Any],
        *,
        caller: str = "caller-a",
        version: str | None = "1.0",
    ) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        async with self.gw.stream(
            "POST",
            f"/agents/{alias}",
            json={"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": method, "params": params},
            headers={**self.headers(caller, version), "Accept": "text/event-stream"},
        ) as resp:
            assert resp.status_code == 200
            if resp.headers.get("content-type", "").startswith("application/json"):
                # Errors raised before the first event come back as a plain JSON-RPC answer.
                return [json.loads(await resp.aread())]
            async for line in resp.aiter_lines():
                if line.startswith("data:"):
                    events.append(json.loads(line[5:].strip()))
        return events


def msg_v10(text: str, **ids: str) -> dict[str, Any]:
    m: dict[str, Any] = {
        "messageId": uuid.uuid4().hex,
        "role": "ROLE_USER",
        "parts": [{"text": text}],
    }
    m.update(ids)
    return {"message": m}


def msg_v03(text: str, **ids: str) -> dict[str, Any]:
    m: dict[str, Any] = {
        "kind": "message",
        "messageId": uuid.uuid4().hex,
        "role": "user",
        "parts": [{"kind": "text", "text": text}],
    }
    m.update(ids)
    return {"message": m}


AGENT_URLS = {"echo": "http://echo.test/", "legacy": "http://legacy.test/"}


def build_registry(cards: dict[str, dict[str, Any]], **pin_overrides: str) -> Registry:
    agents = {
        alias: AgentManifest(
            alias=alias,
            name=alias,
            owner="test",
            state="approved",
            endpoint=url,
            card_url=url + ".well-known/agent-card.json",
            card_sha256=pin_overrides.get(alias, card_pin(cards[alias])),
            allowed_callers=frozenset({"caller-a", "caller-b"}),
            allowed_roles=frozenset({"A2A.Echo"}),
            credential=Credential("bearer_env", "ECHO_DOWNSTREAM_TOKEN")
            if alias == "echo"
            else Credential("none"),
        )
        for alias, url in AGENT_URLS.items()
    }
    callers = {
        name: CallerManifest(name=name, client_id_env=f"TEST_{name.upper().replace('-', '_')}_ID")
        for name in CLIENT_IDS
    }
    return Registry(agents=agents, callers=callers)


def agent_doc(a: AgentManifest) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "alias": a.alias,
        "name": a.name,
        "owner": a.owner,
        "state": a.state,
        "endpoint": a.endpoint,
        "card_url": a.card_url,
        "card_sha256": a.card_sha256,
        "allowed_callers": sorted(a.allowed_callers),
        "allowed_roles": sorted(a.allowed_roles),
        "credential": {"type": a.credential.type}
        | ({"env": a.credential.env} if a.credential.env else {}),
    }
    return doc


def write_yaml(path: Path, doc: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


def write_registry(root: Path, registry: Registry) -> None:
    """Write a registry as manifests, as a merged pull request would leave them."""
    for a in registry.agents.values():
        write_yaml(root / "agents" / f"{a.alias}.yaml", agent_doc(a))
    for c in registry.callers.values():
        doc = {"name": c.name, "client_id_env": c.client_id_env}
        if c.agent is not None:
            doc["agent"] = c.agent
        write_yaml(root / "callers" / f"{c.name}.yaml", doc)


HarnessFactory = Callable[..., Harness]


@pytest.fixture
async def harness(keys: Keys, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Callable[..., Any]]:
    for name, cid in CLIENT_IDS.items():
        monkeypatch.setenv(f"TEST_{name.upper().replace('-', '_')}_ID", cid)
    monkeypatch.setenv("ECHO_DOWNSTREAM_TOKEN", DOWNSTREAM_TOKEN)
    clients: list[httpx.AsyncClient] = []

    async def make(
        ownership: Any = None,
        policy: Any = None,
        audit: Any = None,
        card_urls: dict[str, str] | None = None,
        wrap_agent: Callable[[str, Any], Any] | None = None,
        database_url: str | None = None,
        registry_dir: Path | None = None,
        settings_extra: dict[str, Any] | None = None,
        caller_agents: dict[str, str] | None = None,
        http_json_agent: bool = False,
        **pin_overrides: str,
    ) -> Harness:
        """``card_urls``: where an agent's own card says it lives (default: its manifest
        endpoint). ``wrap_agent(alias, app)``: ASGI middleware in front of an agent.
        ``database_url`` + ``registry_dir``: the registry is written there as YAML and the
        gateway keeps it in the database (REG-007); run the app's lifespan in the test.
        ``http_json_agent``: the ``echo`` agent offers only the HTTP+JSON binding."""
        urls = {**AGENT_URLS, **(card_urls or {})}
        agents = {
            "echo": create_agent_app(urls["echo"], http_json=http_json_agent),
            "legacy": create_agent_app(urls["legacy"], legacy=True),
        }
        cards = {
            "echo": agent_card_to_dict(make_card(urls["echo"], http_json=http_json_agent)),
            "legacy": agent_card_to_dict(make_card(urls["legacy"], legacy=True)),
        }
        served: dict[str, Any] = {
            alias: wrap_agent(alias, app) if wrap_agent else app for alias, app in agents.items()
        }
        registry = build_registry(cards, **pin_overrides)
        if caller_agents:
            callers = {
                name: replace(c, agent=caller_agents.get(name))
                for name, c in registry.callers.items()
            }
            registry = replace(registry, callers=callers)

        def http_factory(manifest: AgentManifest) -> httpx.AsyncClient:
            c = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=served[manifest.alias]),
                headers={"Authorization": "Bearer must-be-replaced"},
            )
            clients.append(c)
            return c

        async def jwks() -> dict[str, Any]:
            return keys.jwks

        audit = audit if audit is not None else MemorySink()
        settings = Settings(
            public_url=GATEWAY,
            issuer=ISSUER,
            audiences=[AUDIENCE],
            user_client_ids=["host-app"],
            database_url=database_url,
            registry_dir=registry_dir or Path("registry"),
            registry_refresh_seconds=3600,
            audit_chain=False,
            chain_keys=[SecretStr(CHAIN_KEY)],
            # Tests run the checks themselves (Harness.check_cards), so none run in between.
            **{"card_check_enabled": False, **(settings_extra or {})},
        )

        if database_url is not None:
            assert registry_dir is not None
            write_registry(registry_dir, registry)
        app = create_app(
            settings,
            registry=None if database_url is not None else registry,
            http_factory=http_factory,
            jwks=jwks,
            audit=audit,
            ownership=ownership,
            policy=policy,
        )
        gw = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=GATEWAY)
        clients.append(gw)
        return Harness(
            gw=gw, keys=keys, audit=audit, agents=agents, registry=registry, app=app, cards=cards
        )

    yield make
    for c in clients:
        await c.aclose()


SQL_TABLES = (
    "task_grant_call",
    "task_grant_task",
    "task_grant",
    "task_root",
    "registry_task",
    "admission_counter",
    "admission_lease",
    "agent_card_state",
    "agent_card_snapshot",
    "registry_agent",
    "registry_caller",
    "suspension",
    "admin_audit",
    "registry_state",
    "owned_tasks",
    "owned_contexts",
    "audit_record",
    "audit_chain_head",
    "alembic_version",
)


@pytest.fixture
async def sql_engine(tmp_path: Path) -> AsyncIterator[Any]:
    """A migrated database: SQLite in tmp_path, or PostgreSQL from A2AGW_TEST_DATABASE_URL
    (emptied first)."""
    from sqlalchemy import text

    from a2agw.store.db import make_engine, upgrade

    url = os.environ.get("A2AGW_TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path / 'gw.db'}"
    engine = make_engine(url)
    async with engine.begin() as conn:
        for table in SQL_TABLES:
            await conn.execute(
                text(
                    f"DROP TABLE IF EXISTS {table} CASCADE"
                    if engine.dialect.name == "postgresql"
                    else f"DROP TABLE IF EXISTS {table}"
                )
            )
    await upgrade(engine)
    yield engine
    await engine.dispose()
