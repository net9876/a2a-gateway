"""Interoperability matrix (M5d): callers and agents on the JavaScript and Go A2A SDKs, over
real sockets through the gateway. Skipped unless A2AGW_TEST_INTEROP names the SDKs to run:

    npm ci --prefix tests/interop/js --ignore-scripts
    (cd tests/interop/go && go build -o interop .)
    A2AGW_TEST_INTEROP=js,go uv run pytest tests/interop

The agents sign their cards, so this also checks REG-008 across implementations.
"""

from __future__ import annotations

import base64
import json
import os
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
)
from jwt.algorithms import ECAlgorithm
from pydantic import SecretStr

from a2agw.app import create_app
from a2agw.audit.events import MemorySink
from a2agw.config import Settings
from a2agw.registry.cards import card_pin
from a2agw.registry.manifests import AgentManifest, CallerManifest, Credential, Registry
from a2agw.registry.signatures import CardKey
from tests.conftest import AUDIENCE, CHAIN_KEY, CLIENT_IDS, ISSUER, Keys, create_agent_app

HERE = Path(__file__).parent
SDKS = [s for s in os.environ.get("A2AGW_TEST_INTEROP", "").split(",") if s]
GO = HERE / "go" / ("interop.exe" if os.name == "nt" else "interop")
BINDINGS = [("JSONRPC", "1.0"), ("JSONRPC", "0.3"), ("HTTP+JSON", "1.0")]
AGENTS = [(sdk, *b) for sdk in SDKS for b in BINDINGS] + [("python", "JSONRPC", "1.0")]
CALLERS = [(sdk, *b) for sdk in SDKS for b in [*BINDINGS, ("auto", "auto")]]

pytestmark = [
    pytest.mark.skipif(not SDKS, reason="set A2AGW_TEST_INTEROP=js,go"),
    pytest.mark.req("PROTO-001"),
    pytest.mark.req("PROTO-002"),
    pytest.mark.req("PROTO-006"),
]


def _command(sdk: str, role: str) -> list[str]:
    return ["node", str(HERE / "js" / f"{role}.mjs")] if sdk == "js" else [str(GO), role]


def _alias(agent: tuple[str, str, str]) -> str:
    return "-".join(agent).lower().replace("+", "-").replace(".", "-")


def _free_ports(count: int) -> list[int]:
    held = [socket.socket() for _ in range(count)]
    for s in held:
        s.bind(("127.0.0.1", 0))
    ports = [int(s.getsockname()[1]) for s in held]
    for s in held:
        s.close()
    return ports


def _wait_for(url: str) -> httpx.Response:
    for _ in range(100):
        try:
            return httpx.get(url)
        except httpx.TransportError:
            time.sleep(0.1)
    raise AssertionError(f"nothing answers at {url}")


class _Server:
    """An ASGI app on a real port, in a thread."""

    def __init__(self, app: Any, port: int) -> None:
        self._server = uvicorn.Server(uvicorn.Config(app, port=port, log_level="warning"))
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(10)


@dataclass
class Setup:
    url: str
    token: str
    audit: MemorySink


@pytest.fixture(scope="module")
def setup(keys: Keys) -> Iterator[Setup]:
    signing = ec.generate_private_key(ec.SECP256R1())
    der = signing.private_bytes(Encoding.DER, PrivateFormat.PKCS8, NoEncryption())
    jwk = json.loads(ECAlgorithm.to_jwk(signing.public_key()))
    card_key = CardKey.parse(json.dumps(jwk | {"kid": "interop", "alg": "ES256"}))
    env = {**os.environ, "INTEROP_CARD_KEY": base64.b64encode(der).decode()}

    gateway_port, *ports = _free_ports(len(AGENTS) + 1)
    processes: list[subprocess.Popen[bytes]] = []
    servers: list[_Server] = []
    os.environ["TEST_INTEROP_CALLER_ID"] = CLIENT_IDS["caller-a"]
    try:
        manifests: dict[str, AgentManifest] = {}
        for agent, port in zip(AGENTS, ports, strict=True):
            sdk, binding, version = agent
            endpoint = f"http://127.0.0.1:{port}/"
            if sdk == "python":
                servers.append(_Server(create_agent_app(endpoint), port))
            else:
                command = [*_command(sdk, "agent"), str(port), binding, version]
                processes.append(subprocess.Popen(command, env=env))  # noqa: S603
            card_url = endpoint + ".well-known/agent-card.json"
            card = _wait_for(card_url).json()
            manifests[_alias(agent)] = AgentManifest(
                alias=_alias(agent),
                name=_alias(agent),
                owner="test",
                state="approved",
                endpoint=endpoint,
                card_url=card_url,
                card_sha256=card_pin(card),
                allowed_callers=frozenset({"interop"}),
                allowed_roles=frozenset(),
                credential=Credential("none"),
                card_keys=() if sdk == "python" else (card_key,),
            )

        async def jwks() -> dict[str, Any]:
            return keys.jwks

        audit = MemorySink()
        url = f"http://127.0.0.1:{gateway_port}"
        app = create_app(
            Settings(
                public_url=url,
                issuer=ISSUER,
                audiences=[AUDIENCE],
                audit_chain=False,
                caller_rate=None,  # the whole matrix is one caller
                agent_rate=None,
                chain_keys=[SecretStr(CHAIN_KEY)],
            ),
            registry=Registry(
                agents=manifests,
                callers={"interop": CallerManifest("interop", "TEST_INTEROP_CALLER_ID")},
            ),
            jwks=jwks,
            audit=audit,
        )
        servers.append(_Server(app, gateway_port))
        _wait_for(url)
        yield Setup(url=url, token=keys.token(CLIENT_IDS["caller-a"]), audit=audit)
    finally:
        for p in processes:
            p.kill()
        for s in servers:
            s.stop()
        os.environ.pop("TEST_INTEROP_CALLER_ID", None)


@pytest.mark.parametrize("agent", AGENTS, ids=_alias)
@pytest.mark.parametrize("caller", CALLERS, ids=_alias)
def test_matrix(setup: Setup, caller: tuple[str, str, str], agent: tuple[str, str, str]) -> None:
    sdk, binding, version = caller
    card_url = f"{setup.url}/agents/{_alias(agent)}/.well-known/agent-card.json"
    done = subprocess.run(  # noqa: S603
        [*_command(sdk, "caller"), card_url, binding, version],
        env={**os.environ, "INTEROP_TOKEN": setup.token},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)

    assert out["offered"] == ["JSONRPC 1.0", "JSONRPC 0.3", "HTTP+JSON 1.0"]
    assert out["send"] == {"state": "completed", "text": "echo: one"}
    assert out["get"] == out["send"]
    assert out["stream"]["text"] == "echo: two"
    assert out["stream"]["states"][-1] == "completed"
    assert out["hold"] == "input_required"
    assert out["resume"] == {"state": "completed", "text": "echo: three"}
    assert out["cancel"] == "canceled"
    assert out["unknown_task"] == "TaskNotFound"
    assert out["push"] == "PushNotificationNotSupported"
    if version != "0.3":
        assert out["list"] == [True]


@pytest.mark.req("REG-008")
def test_every_signed_card_was_accepted(setup: Setup) -> None:
    refused = [e for e in setup.audit.events if e.event == "registry.signature_rejected"]
    assert not refused
