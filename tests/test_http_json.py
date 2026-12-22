"""HTTP+JSON binding (PROTO-006), inbound and downstream. Same gates as JSON-RPC."""

from __future__ import annotations

import json
from typing import Any

import pytest

from a2agw.registry.cards import CardError, downstream_card
from tests.conftest import AGENT_URLS, GATEWAY, msg_v10

pytestmark = pytest.mark.req("PROTO-006")

A2A_JSON = "application/a2a+json"


def _reason(body: dict[str, Any]) -> str:
    return body["error"]["details"][0]["reason"]


async def _send(h: Any, text: str, alias: str = "echo", **kw: Any) -> dict[str, Any]:
    resp = await h.gw.post(
        f"/agents/{alias}/message:send", json=msg_v10(text), headers=h.headers(**kw)
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith(A2A_JSON)
    return resp.json()["task"]


async def _events(h: Any, method: str, path: str, **kw: Any) -> list[dict[str, Any]]:
    async with h.gw.stream(method, path, headers=h.headers(), **kw) as resp:
        assert resp.status_code == 200
        return [json.loads(x[5:]) async for x in resp.aiter_lines() if x.startswith("data:")]


@pytest.mark.parametrize("alias", ["echo", "legacy"])
async def test_send_get_list_cancel(harness: Any, alias: str) -> None:
    h = await harness()
    task = await _send(h, "hello", alias)
    assert task["status"]["state"] == "TASK_STATE_COMPLETED"
    assert task["artifacts"][0]["parts"][0]["text"] == "echo: hello"

    got = await h.gw.get(f"/agents/{alias}/tasks/{task['id']}", headers=h.headers())
    assert got.status_code == 200 and got.json()["id"] == task["id"]

    held = await _send(h, "hold on", alias)
    canceled = await h.gw.post(f"/agents/{alias}/tasks/{held['id']}:cancel", headers=h.headers())
    assert canceled.json()["status"]["state"] == "TASK_STATE_CANCELED"

    listed = (await h.gw.get(f"/agents/{alias}/tasks?pageSize=1", headers=h.headers())).json()
    assert len(listed["tasks"]) == 1 and listed["totalSize"] == 2 and listed["nextPageToken"]


async def test_streaming_and_subscribe(harness: Any) -> None:
    h = await harness()
    events = await _events(h, "POST", "/agents/echo/message:stream", json=msg_v10("streamed"))
    assert "echo: streamed" in str(events) and "TASK_STATE_COMPLETED" in str(events)

    # A finished task cannot be subscribed to: the agent's own error comes back.
    done = await _send(h, "x")
    resp = await h.gw.get(f"/agents/echo/tasks/{done['id']}:subscribe", headers=h.headers())
    assert resp.status_code == 400 and _reason(resp.json()) == "UNSUPPORTED_OPERATION"


@pytest.mark.parametrize("version", ["1.0", "0.3"])
async def test_agent_with_only_http_json(harness: Any, version: str) -> None:
    """JSON-RPC callers of either version reach an agent that offers only HTTP+JSON."""
    from tests.conftest import msg_v03

    h = await harness(http_json_agent=True)
    if version == "1.0":
        body = await h.rpc("echo", "SendMessage", msg_v10("hi"))
        task = body["result"]["task"]
        get = "GetTask"
    else:
        body = await h.rpc("echo", "message/send", msg_v03("hi"), version=None)
        task = body["result"]
        get = "tasks/get"
    header = version if version == "1.0" else None
    assert task["artifacts"][0]["parts"][0]["text"] == "echo: hi"
    got = await h.rpc("echo", get, {"id": task["id"]}, version=header)
    assert got["result"]["id"] == task["id"]
    assert {r["host"] for r in h.agents["echo"].requests} == {"echo.test"}
    assert h.agents["echo"].authorization[-1] == "Bearer downstream-secret-for-echo"

    events = await _events(h, "POST", "/agents/echo/message:stream", json=msg_v10("s"))
    assert "echo: s" in str(events)
    # An agent error keeps its code across the bindings (PROTO-004).
    done = await h.gw.post(f"/agents/echo/tasks/{task['id']}:cancel", headers=h.headers())
    assert done.status_code == 400 and _reason(done.json()) == "TASK_NOT_CANCELABLE"


async def test_card_offers_the_binding(harness: Any) -> None:
    h = await harness()
    card = (await h.gw.get("/agents/echo/.well-known/agent-card.json", headers=h.headers())).json()
    assert [
        (i["protocolBinding"], i["protocolVersion"], i["url"]) for i in card["supportedInterfaces"]
    ] == [
        ("JSONRPC", "1.0", f"{GATEWAY}/agents/echo"),
        ("JSONRPC", "0.3", f"{GATEWAY}/agents/echo"),
        ("HTTP+JSON", "1.0", f"{GATEWAY}/agents/echo"),
    ]
    assert card["url"] == f"{GATEWAY}/agents/echo"  # the 0.3 view stays JSON-RPC
    assert card["preferredTransport"] == "JSONRPC"


def test_agent_without_a_usable_binding_is_refused() -> None:
    from echo_agent import make_card

    for binding, version in (("GRPC", "1.0"), ("HTTP+JSON", "0.3")):
        card = make_card(AGENT_URLS["echo"])
        del card.supported_interfaces[1:]
        card.supported_interfaces[0].protocol_binding = binding
        card.supported_interfaces[0].protocol_version = version
        with pytest.raises(CardError):
            downstream_card(card, AGENT_URLS["echo"])


# --- the gates ---------------------------------------------------------------------------

ENDPOINTS = [
    ("POST", "/message:send"),
    ("POST", "/message:stream"),
    ("GET", "/tasks"),
    ("GET", "/tasks/t1"),
    ("POST", "/tasks/t1:cancel"),
    ("GET", "/tasks/t1:subscribe"),
    ("POST", "/tasks/t1:subscribe"),
    ("GET", "/tasks/t1/pushNotificationConfigs"),
    ("POST", "/tasks/t1/pushNotificationConfigs"),
    ("GET", "/tasks/t1/pushNotificationConfigs/p1"),
    ("DELETE", "/tasks/t1/pushNotificationConfigs/p1"),
    ("GET", "/extendedAgentCard"),
]


@pytest.mark.req("IDN-001")
@pytest.mark.req("AUZ-001")
@pytest.mark.parametrize(("method", "path"), ENDPOINTS)
async def test_every_endpoint_authenticates_and_authorizes(
    harness: Any, method: str, path: str
) -> None:
    h = await harness()
    assert (await h.gw.request(method, "/agents/echo" + path)).status_code == 401
    denied = await h.gw.request(method, "/agents/echo" + path, headers=h.headers("caller-c"))
    unknown = await h.gw.request(method, "/agents/nope" + path, headers=h.headers("caller-c"))
    assert denied.status_code == unknown.status_code == 404
    assert denied.content == unknown.content
    assert not [r for r in h.agents["echo"].requests if "a2a-gateway-chain" in r]


@pytest.mark.req("TSK-002")
@pytest.mark.req("TSK-003")
async def test_foreign_tasks_look_unknown(harness: Any) -> None:
    h = await harness()
    held = await _send(h, "hold")
    b = h.headers("caller-b")
    for method, path in (
        ("GET", "/tasks/{id}"),
        ("POST", "/tasks/{id}:cancel"),
        ("GET", "/tasks/{id}:subscribe"),
    ):
        url = "/agents/echo" + path
        foreign = await h.gw.request(method, url.replace("{id}", held["id"]), headers=b)
        unknown = await h.gw.request(method, url.replace("{id}", "nope"), headers=b)
        assert foreign.status_code == unknown.status_code == 404
        assert _reason(foreign.json()) == "TASK_NOT_FOUND"
        assert foreign.json() == unknown.json()
    resp = await h.gw.post(
        "/agents/echo/message:send", json=msg_v10("more", taskId=held["id"]), headers=b
    )
    assert resp.status_code == 404
    assert (await h.gw.get("/agents/echo/tasks", headers=b)).json()["totalSize"] == 0


@pytest.mark.req("PROTO-001")
async def test_only_version_1_0(harness: Any) -> None:
    """The 0.3 form of this binding is not served; no header means 0.3."""
    h = await harness()
    for version in (None, "0.3", "9.9"):
        resp = await h.gw.post(
            "/agents/echo/message:send", json=msg_v10("x"), headers=h.headers(version=version)
        )
        assert resp.status_code == 400 and _reason(resp.json()) == "VERSION_NOT_SUPPORTED"


@pytest.mark.req("PROTO-003")
async def test_push_and_extended_card_are_refused(harness: Any) -> None:
    h = await harness()
    push = await h.gw.get("/agents/echo/tasks/t/pushNotificationConfigs", headers=h.headers())
    assert _reason(push.json()) == "PUSH_NOTIFICATION_NOT_SUPPORTED"
    card = await h.gw.get("/agents/echo/extendedAgentCard", headers=h.headers())
    assert _reason(card.json()) == "EXTENDED_AGENT_CARD_NOT_CONFIGURED"


@pytest.mark.req("PROTO-005")
@pytest.mark.req("BUD-002")
async def test_size_and_rate_limits(harness: Any) -> None:
    h = await harness(settings_extra={"max_request_bytes": 1024, "caller_rate": "1/min"})
    big = await h.gw.post(
        "/agents/echo/message:send", json=msg_v10("x" * 2000), headers=h.headers()
    )
    assert big.status_code == 413
    await _send(h, "first")
    limited = await h.gw.get("/agents/echo/tasks", headers=h.headers())
    assert limited.status_code == 429 and int(limited.headers["retry-after"]) >= 1


@pytest.mark.req("AUD-001")
async def test_audit_names_the_binding(harness: Any) -> None:
    h = await harness()
    await _send(h, "private text")
    await h.rpc("echo", "SendMessage", msg_v10("private text"))
    calls = [e for e in h.audit.events if e.event == "a2a.call"]
    assert [(e.binding, e.method, e.inbound_version) for e in calls] == [
        ("HTTP+JSON", "SendMessage", "1.0"),
        ("JSONRPC", "SendMessage", "1.0"),
    ]
    assert "private text" not in "".join(e.to_json() for e in calls)
