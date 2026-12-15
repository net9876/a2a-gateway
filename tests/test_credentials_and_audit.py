"""Acceptance 5 (no token passthrough) and 6 (one audit event per call, nothing secret in it)."""

from __future__ import annotations

from typing import Any

import pytest

from tests.conftest import DOWNSTREAM_TOKEN, msg_v03, msg_v10


@pytest.mark.req("IDN-003")
@pytest.mark.req("SEC-001")
async def test_agent_sees_only_the_gateway_credential(harness: Any) -> None:
    h = await harness()
    caller_headers = h.headers("caller-a")
    caller_token = caller_headers["Authorization"]
    await h.rpc("echo", "SendMessage", msg_v10("hi"))
    await h.rpc("legacy", "message/send", msg_v03("hi"), version=None)
    echo_seen = h.agents["echo"].authorization
    legacy_seen = h.agents["legacy"].authorization
    assert echo_seen and legacy_seen
    assert set(echo_seen) == {f"Bearer {DOWNSTREAM_TOKEN}"}
    assert set(legacy_seen) == {None}  # credential "none": nothing sent, not even the factory's
    assert caller_token not in echo_seen + legacy_seen


@pytest.mark.req("AUD-001")
@pytest.mark.req("IDN-004")
async def test_one_audit_event_per_call_without_secrets(harness: Any) -> None:
    h = await harness()
    body = await h.rpc("echo", "SendMessage", msg_v10("secret payload text"))
    task_id = body["result"]["task"]["id"]
    await h.rpc("legacy", "message/send", msg_v03("x"), version=None)
    await h.rpc("echo", "GetTask", {"id": task_id}, caller="caller-b")

    calls = [e for e in h.audit.events if e.event == "a2a.call"]
    assert [
        (e.method, e.alias, e.inbound_version, e.outbound_version, e.outcome) for e in calls
    ] == [
        ("SendMessage", "echo", "1.0", "1.0", "ok"),
        ("SendMessage", "legacy", "0.3", "0.3", "ok"),
        ("GetTask", "echo", "1.0", "1.0", "task_not_found"),
    ]
    first = calls[0]
    assert first.task_id == task_id and first.context_id
    assert (
        first.caller == "caller-a"
        and first.client_id == "client-a"
        and first.duration_ms is not None
    )
    assert calls[2].decision == "deny" and calls[2].caller == "caller-b"

    blob = "\n".join(e.to_json() for e in h.audit.events)
    assert "secret payload text" not in blob
    assert DOWNSTREAM_TOKEN not in blob
    assert h.headers("caller-a")["Authorization"].split()[1][:40] not in blob


@pytest.mark.req("AUD-001")
async def test_streaming_call_audited_once(harness: Any) -> None:
    h = await harness()
    await h.stream("echo", "SendStreamingMessage", msg_v10("s"))
    calls = [e for e in h.audit.events if e.event == "a2a.call"]
    assert len(calls) == 1 and calls[0].method == "SendStreamingMessage" and calls[0].task_id


@pytest.mark.req("PROTO-004")
async def test_unreachable_agent_is_generic_internal_error(harness: Any) -> None:
    h = await harness()
    await h.rpc("echo", "SendMessage", msg_v10("warm up"))  # resolve the card first

    async def boom(scope: Any, receive: Any, send: Any) -> None:
        raise ConnectionError("agent down")

    h.agents["echo"].app = boom
    body = await h.rpc("echo", "SendMessage", msg_v10("again"))
    assert body["error"]["code"] == -32603
    assert "agent down" not in str(body)
    assert h.audit.events[-1].outcome == "downstream_unavailable"
