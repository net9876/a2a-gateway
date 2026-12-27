"""Policy decision point (AUZ-001, AUZ-003): OPA client fails closed; OPA and the in-process
allow-list agree. The parity and gateway tests need a real OPA (A2AGW_TEST_OPA_URL; CI starts
one)."""

from __future__ import annotations

import itertools
import json
import os
from typing import Any

import httpx
import pytest

from a2agw.identity.principal import Principal
from a2agw.policy.allowlist import AllowListPolicy
from a2agw.policy.opa import OpaPolicy
from a2agw.policy.pdp import PDP_UNAVAILABLE, Decision, policy_input, registry_data
from tests.conftest import AGENT_URLS, build_registry, msg_v10

OPA_URL = os.environ.get("A2AGW_TEST_OPA_URL")
needs_opa = pytest.mark.skipif(not OPA_URL, reason="set A2AGW_TEST_OPA_URL to a running OPA")

DATA = {
    "agents": {
        "echo": {"state": "approved", "allowed_callers": ["orch"], "allowed_roles": ["A2A.Echo"]},
        "payments": {
            "state": "approved",
            "allowed_callers": ["orch"],
            "allowed_roles": [],
            "user_roles": ["Pay"],
            "user_required": True,
        },
        "old": {"state": "retired", "allowed_callers": ["orch"], "allowed_roles": []},
    }
}
ORCH = Principal(kind="agent", client_id="c1", caller="orch")


def _opa(handler: Any) -> OpaPolicy:
    return OpaPolicy(
        "http://opa.test", client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )


@pytest.mark.req("AUZ-003")
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500),
        httpx.Response(200, json={}),  # undefined decision
        httpx.Response(200, json={"result": "yes"}),
        httpx.Response(200, json={"result": {"allow": "true", "policy_id": "x"}}),
    ],
)
async def test_opa_fails_closed(response: httpx.Response) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(204) if request.method == "PUT" else response

    pdp = _opa(handler)
    await pdp.load_data(DATA)
    d = await pdp.decide(policy_input(ORCH, "agent.call", "echo", "r1"))
    assert not d.allow
    if response.status_code == 500 or "result" not in json.loads(response.content or b"{}"):
        assert d.policy_id == PDP_UNAVAILABLE


@pytest.mark.req("AUZ-003")
async def test_opa_unreachable_denies() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    pdp = _opa(handler)
    await pdp.load_data(DATA)  # does not raise
    d = await pdp.decide(policy_input(ORCH, "agent.call", "echo", "r1"))
    assert (d.allow, d.policy_id) == (False, PDP_UNAVAILABLE)


@pytest.mark.req("AUZ-003")
async def test_opa_repushes_lost_data_once() -> None:
    calls: list[str] = []
    state = {"loaded": False}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        if request.method == "PUT":
            state["loaded"] = True
            return httpx.Response(204)
        if not state["loaded"]:
            return httpx.Response(
                200, json={"result": {"allow": False, "policy_id": "a2agw.registry_not_loaded"}}
            )
        return httpx.Response(200, json={"result": {"allow": True, "policy_id": "a2agw.allow"}})

    pdp = _opa(handler)
    pdp._data = DATA  # as if OPA restarted after the startup push
    d = await pdp.decide(policy_input(ORCH, "agent.call", "echo", "r1"))
    assert d.allow and calls == ["POST", "PUT", "POST"]


def test_decision_from_doc() -> None:
    assert Decision.from_doc(None).policy_id == PDP_UNAVAILABLE
    assert not Decision.from_doc({"allow": 1, "policy_id": "p"}).allow


PRINCIPALS = [
    ORCH,
    Principal(kind="agent", client_id="c2", caller="other"),
    Principal(kind="agent", client_id="c3", caller="other", roles=frozenset({"A2A.Echo"})),
    Principal(kind="user", client_id="host", user_id="u1", roles=frozenset({"A2A.Echo"})),
    Principal(kind="user", client_id="host", user_id="u2", caller="orch"),
    Principal("agent_for_user", "c1", "orch", "u1", frozenset({"Pay"}), "t"),
    Principal("agent_for_user", "c1", "orch", "u1", frozenset({"A2A.Echo"}), "t"),
    Principal("agent_for_user", "c2", "other", "u1", frozenset({"Pay", "A2A.Echo"}), "t"),
    Principal("agent_for_user", "c1", "orch", None, frozenset({"Pay"}), "t"),
]


@needs_opa
@pytest.mark.req("AUZ-003")
async def test_opa_and_allowlist_agree() -> None:
    assert OPA_URL
    opa = OpaPolicy(OPA_URL)
    local = AllowListPolicy()
    await opa.load_data(DATA)
    await local.load_data(DATA)
    try:
        for p, action, alias in itertools.product(
            PRINCIPALS,
            ["agent.call", "agent.discover", "agent.delete"],
            ["echo", "payments", "old", "nope"],
        ):
            req = policy_input(p, action, alias, "r")  # type: ignore[arg-type]
            assert await opa.decide(req) == await local.decide(req), (p, action, alias)
    finally:
        await opa.aclose()


@needs_opa
@pytest.mark.req("AUZ-003")
async def test_gateway_with_opa(harness: Any) -> None:
    assert OPA_URL
    h = await harness(policy=OpaPolicy(OPA_URL))
    body = await h.rpc("echo", "SendMessage", msg_v10("via opa"))
    assert body["result"]["task"]["status"]["state"] == "TASK_STATE_COMPLETED"
    resp = await h.gw.get("/agents/echo/.well-known/agent-card.json", headers=h.headers("caller-c"))
    assert resp.status_code == 404
    denied = [e for e in h.audit.events if e.event == "access.denied"]
    assert denied[-1].policy_id == "a2agw.not_allowed"


async def test_gateway_denies_with_503_when_pdp_is_down(harness: Any) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    h = await harness(policy=_opa(handler))
    resp = await h.gw.get("/agents/echo/.well-known/agent-card.json", headers=h.headers())
    assert (resp.status_code, resp.json()) == (503, {"error": "policy_unavailable"})
    assert h.audit.events[-1].policy_id == PDP_UNAVAILABLE


def test_registry_data_shape() -> None:
    reg = build_registry({a: {} for a in AGENT_URLS}, echo="0" * 64, legacy="0" * 64)
    data = registry_data(reg)
    assert data["agents"]["echo"]["allowed_callers"] == ["caller-a", "caller-b"]
    assert data["agents"]["echo"]["state"] == "approved"
