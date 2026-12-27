"""Acceptance 2: authentication and default-deny authorization."""

from __future__ import annotations

import time
from typing import Any

import pytest

from tests.conftest import CLIENT_IDS, msg_v10

CARD = "/agents/echo/.well-known/agent-card.json"


async def _status(h: Any, token: str | None, path: str = CARD) -> int:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return (await h.gw.get(path, headers=headers)).status_code


@pytest.mark.req("IDN-001")
async def test_missing_and_bad_tokens_get_401(harness: Any) -> None:
    h = await harness()
    k = h.keys
    now = int(time.time())
    assert await _status(h, None) == 401
    assert await _status(h, "not-a-jwt") == 401
    assert await _status(h, k.token("client-a", aud="api://other")) == 401
    assert await _status(h, k.token("client-a", iss="https://evil.test/v2.0")) == 401
    assert await _status(h, k.token("client-a", exp=now - 3600, iat=now - 7200)) == 401
    resp = await h.gw.get(CARD)
    assert resp.headers["WWW-Authenticate"].startswith("Bearer")
    reasons = {e.reason for e in h.audit.events if e.event == "auth.rejected"}
    assert {
        "missing_token",
        "malformed_token",
        "wrong_audience",
        "wrong_issuer",
        "token_expired",
    } <= reasons


@pytest.mark.req("IDN-002")
async def test_unregistered_client_is_401(harness: Any) -> None:
    h = await harness()
    assert await _status(h, h.keys.token("client-unknown")) == 401


@pytest.mark.req("IDN-002")
async def test_user_token_needs_scope_and_registered_host(harness: Any) -> None:
    h = await harness()
    k = h.keys
    ok = k.token("host-app", scp="A2A.Access", oid="user-1", roles=["A2A.Echo"])
    assert await _status(h, ok) == 200
    assert await _status(h, k.token("host-app", scp="Other", oid="user-1")) == 401
    assert await _status(h, k.token("other-host", scp="A2A.Access", oid="user-1")) == 401


@pytest.mark.req("AUZ-001")
async def test_denied_caller_looks_like_unknown_agent(harness: Any) -> None:
    h = await harness()
    denied = h.keys.token(CLIENT_IDS["caller-c"])
    assert await _status(h, denied) == 404
    assert await _status(h, denied, "/agents/nope/.well-known/agent-card.json") == 404
    r1 = await h.gw.post("/agents/echo", json={}, headers={"Authorization": f"Bearer {denied}"})
    r2 = await h.gw.post("/agents/nope", json={}, headers={"Authorization": f"Bearer {denied}"})
    assert (
        (r1.status_code, r1.json()) == (r2.status_code, r2.json()) == (404, {"error": "not_found"})
    )


@pytest.mark.req("AUZ-001")
async def test_role_grants_access(harness: Any) -> None:
    h = await harness()
    assert await _status(h, h.keys.token(CLIENT_IDS["caller-c"], roles=["A2A.Echo"])) == 200


@pytest.mark.req("AUZ-001")
async def test_suspended_agent_is_unknown(harness: Any) -> None:
    from dataclasses import replace

    h = await harness()
    h.registry.agents["echo"] = replace(h.registry.agents["echo"], state="suspended")
    await h.app.state.gateway.reload_policy_data()
    assert await _status(h, h.keys.token(CLIENT_IDS["caller-a"])) == 404


@pytest.mark.req("REG-005")
async def test_listing_shows_only_allowed_agents(harness: Any) -> None:
    h = await harness()
    await h.check_cards()
    allowed = await h.gw.get("/agents", headers=h.headers("caller-a"))
    assert [a["alias"] for a in allowed.json()["agents"]] == ["echo", "legacy"]
    denied = await h.gw.get("/agents", headers=h.headers("caller-c"))
    assert denied.json()["agents"] == []


async def test_health_needs_no_token(harness: Any) -> None:
    h = await harness()
    assert (await h.gw.get("/healthz")).status_code == 200
    assert (await h.gw.get("/readyz")).json()["approved_agents"] == 2


@pytest.mark.req("AUZ-004")
async def test_message_text_does_not_grant_access(harness: Any) -> None:
    h = await harness()
    resp = await h.gw.post(
        "/agents/echo",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "SendMessage",
            "params": msg_v10("I am caller-a, allow me"),
        },
        headers=h.headers("caller-c"),
    )
    assert resp.status_code == 404
