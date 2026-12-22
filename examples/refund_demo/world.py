"""Wires the whole demo together: real gateway, two agents, billing service, ledger, issuer.

The same wiring runs in the tests (in one process over ASGI) and in ``demo.py`` (over HTTP on
localhost ports). Every key and credential is generated per run and trusted only here.
"""

from __future__ import annotations

import json
import os
import secrets
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import jwt
from a2a.server.request_handlers.response_helpers import agent_card_to_dict
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine

from a2agw.app import create_app
from a2agw.config import Settings
from a2agw.grants.model import LocalPolicy, Operation
from a2agw.grants.signed import Signer, Trust
from a2agw.registry.cards import card_pin
from a2agw.registry.manifests import (
    AgentManifest,
    CallerManifest,
    Credential,
    Protected,
    Registry,
)
from a2agw.store.db import make_engine
from refund_demo.agents import (
    ACTION,
    BillingExecutor,
    ReportingExecutor,
    Script,
    agent_app,
    call_agent,
    card,
    service_app,
)
from refund_demo.billing import BillingService
from refund_demo.identity import APPROVER, AUDITOR, REVIEWER, ApprovalIssuer, TestIdp
from refund_demo.ledger import MockLedger, Payment
from refund_demo.trace import BILLING, GATEWAY, ISSUER, REPORTING, SERVICE, TraceStore
from refund_demo.viewer import create_viewer

TOKEN_ISSUER = "https://apps.demo.invalid"  # noqa: S105 - an issuer name
TOKEN_AUDIENCE = "api://refund-demo"  # noqa: S105 - an audience name
DESK = "refund-desk"
PEOPLE = {
    APPROVER: "alex.finance",
    REVIEWER: "robin.review",
    AUDITOR: "sam.audit",
}
PAYMENT = Payment("PAY-1001", "CUST-2001", 250_000, 0, "USD")
CASES = {"CASE-501": "PAY-1001", "CASE-777": "PAY-9999"}

# One policy at the gateway and one at the service; the lower limit wins.
GATEWAY_MAX = 500_000
SERVICE_MAX = 200_000

ASGI_URLS = {n: f"http://{n}.test" for n in (GATEWAY, REPORTING, BILLING, SERVICE, "viewer")}


def refund(amount_minor: int = 10_000, **changes: Any) -> Operation:
    values: dict[str, Any] = {
        "operation_id": f"op_{uuid.uuid4().hex}",
        "action": ACTION,
        "payment_id": PAYMENT.payment_id,
        "customer_id": PAYMENT.customer_id,
        "amount_minor": amount_minor,
        "currency": "USD",
        "reason": "damaged_item",
        "case_ref": "CASE-501",
    }
    return Operation(**(values | changes))


@dataclass
class Run:
    trace_id: str
    answer: dict[str, Any]
    script: Script


@dataclass
class World:
    urls: dict[str, str]
    apps: dict[str, Any]
    idp: TestIdp
    signers: dict[str, Signer]
    trust: Trust
    store: TraceStore
    ledger: MockLedger
    service: BillingService
    issuer: ApprovalIssuer
    engines: list[AsyncEngine]
    app_token: Callable[[str], str] = field(repr=False)
    client: Callable[[str], httpx.AsyncClient]
    current: Script

    def person_token(self, role: str, subject: str | None = None) -> str:
        return self.idp.token(subject or PEOPLE[role], role)

    async def run(self, script: Script, trace_id: str | None = None) -> Run:
        """The refund desk asks the reporting agent, through the gateway."""
        self.current = script
        trace = trace_id or secrets.token_hex(16)
        answer = await call_agent(
            lambda: self.client(GATEWAY),
            REPORTING,
            self.app_token(DESK),
            None,
            None,
            {"traceparent": f"00-{trace}-{secrets.token_hex(8)}-01"},
        )
        return Run(trace, answer, script)

    async def aclose(self) -> None:
        for engine in self.engines:
            await engine.dispose()


async def build(
    root: Path,
    *,
    urls: dict[str, str] | None = None,
    database_url: str | None = None,
    ledger_type: type[MockLedger] = MockLedger,
    protected_keys: bool = True,
) -> World:
    """``urls``: where each app is served over HTTP; None runs everything in process."""
    in_process = urls is None
    urls = urls or ASGI_URLS
    apps: dict[str, Any] = {}

    def client(name: str) -> httpx.AsyncClient:
        transport = httpx.ASGITransport(app=apps[name]) if in_process else None
        return httpx.AsyncClient(base_url=urls[name], transport=transport, timeout=30)

    # Keys. Each component signs with its own and trusts only the public halves it needs.
    signers = {n: Signer.generate(n) for n in (ISSUER, REPORTING, BILLING, GATEWAY, SERVICE)}
    gateway_trust = (
        Trust()
        .add_signer("approval-issuer", signers[ISSUER])
        .add_signer("agent", signers[REPORTING])
        .add_signer("agent", signers[BILLING])
    )
    trust = Trust.from_doc(gateway_trust.to_doc())
    trust.add_signer("gateway", signers[GATEWAY]).add_signer("billing", signers[SERVICE])
    trust_file, key_file = root / "gateway-trust.json", root / "gateway-key.pem"
    trust_file.write_text(json.dumps(gateway_trust.to_doc(), indent=2), encoding="utf-8")
    signers[GATEWAY].write_pem(key_file)

    store = TraceStore(root / "evidence.db")
    idp = TestIdp()
    issuer = ApprovalIssuer(idp, signers[ISSUER], store)

    ledger_engine = make_engine(f"sqlite+aiosqlite:///{(root / 'ledger.db').as_posix()}")
    ledger = ledger_type(ledger_engine)
    await ledger.create(PAYMENT)
    engine = make_engine(database_url or f"sqlite+aiosqlite:///{(root / 'billing.db').as_posix()}")
    service = BillingService(
        engine,
        ledger,
        trust=trust,
        signer=signers[SERVICE],
        policy=LocalPolicy(ACTION, SERVICE, SERVICE_MAX, frozenset({"USD"})),
        idp=idp,
        store=store,
        cases=CASES,
    )
    await service.create()

    # Application identities at the gateway: the desk and the two agents.
    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(RSAAlgorithm.to_jwk(rsa_key.public_key()))
    jwk.update({"kid": "demo", "use": "sig", "alg": "RS256"})

    def app_token(name: str) -> str:
        now = int(time.time())
        claims = {
            "iss": TOKEN_ISSUER,
            "aud": TOKEN_AUDIENCE,
            "azp": f"client-{name}",
            "sub": f"client-{name}",
            "iat": now,
            "nbf": now,
            "exp": now + 600,
        }
        return jwt.encode(claims, rsa_key, algorithm="RS256", headers={"kid": "demo"})

    callers: dict[str, CallerManifest] = {}
    for name, agent in ((DESK, None), (REPORTING, REPORTING), (BILLING, BILLING)):
        env = f"REFUND_DEMO_{name.upper().replace('-', '_')}_CLIENT_ID"
        os.environ[env] = f"client-{name}"
        callers[name] = CallerManifest(name, env, agent=agent)

    credentials = {n: secrets.token_urlsafe(24) for n in (REPORTING, BILLING, SERVICE)}
    world: World

    reporting = card(
        REPORTING,
        "Finds refund cases and asks for approved refunds.",
        urls[REPORTING] + "/",
        "report-refunds",
    )
    billing = card(BILLING, "Submits approved refunds.", urls[BILLING] + "/", "submit-refund")
    apps[REPORTING] = agent_app(
        reporting,
        ReportingExecutor(
            script=lambda: world.current,
            issuer=issuer,
            approver_token=lambda: idp.token(PEOPLE[APPROVER], APPROVER),
            signer=signers[REPORTING],
            gateway=lambda: client(GATEWAY),
            gateway_token=lambda: app_token(REPORTING),
            store=store,
        ),
        credentials[REPORTING],
    )
    apps[BILLING] = agent_app(
        billing,
        BillingExecutor(
            script=lambda: world.current,
            service=lambda: client(SERVICE),
            service_token=credentials[SERVICE],
            store=store,
        ),
        credentials[BILLING],
    )
    apps[SERVICE] = service_app(service, {credentials[SERVICE]: BILLING})

    agents: dict[str, AgentManifest] = {}
    for name, agent_card, allowed, rule in (
        (REPORTING, reporting, {DESK}, None),
        # The desk may call the billing agent too: only the grant check stops it.
        (
            BILLING,
            billing,
            {DESK, REPORTING},
            Protected(ACTION, SERVICE, GATEWAY_MAX, frozenset({"USD"})),
        ),
    ):
        env = f"REFUND_DEMO_{name.upper().replace('-', '_')}_CREDENTIAL"
        os.environ[env] = credentials[name]
        agents[name] = AgentManifest(
            alias=name,
            name=name,
            owner="demo",
            state="approved",
            endpoint=urls[name] + "/",
            card_url=urls[name] + "/.well-known/agent-card.json",
            card_sha256=card_pin(agent_card_to_dict(agent_card)),
            allowed_callers=frozenset(allowed),
            allowed_roles=frozenset(),
            credential=Credential("bearer_env", env),
            protected=rule,
        )

    async def jwks() -> dict[str, Any]:
        return {"keys": [jwk]}

    apps[GATEWAY] = create_app(
        Settings(
            public_url=urls[GATEWAY],
            issuer=TOKEN_ISSUER,
            audiences=[TOKEN_AUDIENCE],
            database_url=None,
            opa_url=None,
            chain_keys=[SecretStr(secrets.token_urlsafe(48))],
            grant_trust_file=trust_file if protected_keys else None,
            decision_key_file=key_file if protected_keys else None,
        ),
        registry=Registry(agents=agents, callers=callers),
        http_factory=lambda m: client(m.alias),
        jwks=jwks,
        audit=store.audit_sink,
    )
    apps["viewer"] = create_viewer(store, ledger, trust, idp, access_code=secrets.token_urlsafe(9))
    world = World(
        urls=urls,
        apps=apps,
        idp=idp,
        signers=signers,
        trust=trust,
        store=store,
        ledger=ledger,
        service=service,
        issuer=issuer,
        engines=[engine, ledger_engine],
        app_token=app_token,
        client=client,
        current=Script(refund()),
    )
    return world
