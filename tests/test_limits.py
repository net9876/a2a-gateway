"""Request size limit and downstream timeouts (PROTO-005)."""

from __future__ import annotations

from typing import Any

import anyio
import pytest
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from tests.conftest import msg_v10

pytestmark = pytest.mark.req("PROTO-005")


class SlowPosts:
    """Delays the agent's answer to every POST (cards stay fast)."""

    def __init__(self, app: ASGIApp, delay: float) -> None:
        self.app = app
        self.delay = delay

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return

        async def slow_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                await anyio.sleep(self.delay)
            await send(message)

        await self.app(scope, receive, slow_send)


def slow(delay: float):  # type: ignore[no-untyped-def]
    return lambda _alias, app: SlowPosts(app, delay)


async def test_oversized_request_is_refused_before_the_agent(harness: Any) -> None:
    h = await harness(settings_extra={"max_request_bytes": 2048})
    body = {
        "jsonrpc": "2.0",
        "id": "1",
        "method": "SendMessage",
        "params": msg_v10("x" * 4096),
    }
    resp = await h.gw.post("/agents/echo", json=body, headers=h.headers())
    assert resp.status_code == 413
    assert resp.json() == {"error": "request_too_large"}
    assert not [r for r in h.agents["echo"].requests if "content-type" in r]
    event = h.audit.events[-1]
    assert (event.event, event.reason, event.alias) == (
        "request.rejected",
        "request_too_large",
        "echo",
    )


async def test_declared_length_over_the_limit_is_refused(harness: Any) -> None:
    h = await harness(settings_extra={"max_request_bytes": 2048})

    async def chunks():  # type: ignore[no-untyped-def]
        for _ in range(4):
            yield b"x" * 1024

    resp = await h.gw.post(
        "/agents/echo",
        content=chunks(),
        headers={**h.headers(), "Content-Type": "application/json"},
    )
    assert resp.status_code == 413


async def test_request_within_the_limit_passes(harness: Any) -> None:
    h = await harness(settings_extra={"max_request_bytes": 2048})
    out = await h.rpc("echo", "SendMessage", msg_v10("small"))
    assert "result" in out, out


async def test_slow_agent_hits_the_request_deadline(harness: Any) -> None:
    h = await harness(wrap_agent=slow(2.0), settings_extra={"request_timeout_seconds": 0.2})
    with anyio.fail_after(1.5):
        out = await h.rpc("echo", "SendMessage", msg_v10("hello"))
    assert out["error"]["message"] == "The agent could not be reached"
    calls = [e for e in h.audit.events if e.event == "a2a.call"]
    assert calls[-1].outcome == "downstream_timeout"


async def test_stream_idle_timeout(harness: Any) -> None:
    h = await harness(wrap_agent=slow(2.0), settings_extra={"stream_idle_seconds": 0.2})
    with anyio.fail_after(1.5):
        events = await h.stream("echo", "SendStreamingMessage", msg_v10("hello"))
    assert "error" in events[-1], events
    calls = [e for e in h.audit.events if e.event == "a2a.call"]
    assert calls[-1].outcome == "downstream_timeout"


async def test_get_task_has_a_deadline(harness: Any) -> None:
    wrappers: list[SlowPosts] = []

    def wrap(_alias: str, app: ASGIApp) -> SlowPosts:
        wrappers.append(SlowPosts(app, 0.0))
        return wrappers[-1]

    h = await harness(wrap_agent=wrap, settings_extra={"request_timeout_seconds": 0.2})
    sent = await h.rpc("echo", "SendMessage", msg_v10("hello"))
    task_id = sent["result"]["task"]["id"]
    for w in wrappers:
        w.delay = 2.0
    with anyio.fail_after(1.5):
        out = await h.rpc("echo", "GetTask", {"id": task_id})
    assert out["error"]["message"] == "The agent could not be reached"
    calls = [e for e in h.audit.events if e.event == "a2a.call"]
    assert (calls[-1].method, calls[-1].outcome) == ("GetTask", "downstream_timeout")
