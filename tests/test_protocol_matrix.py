"""Acceptance 1: inbound 1.0/0.3 x downstream 1.0/0.3, send, stream, get, cancel."""

from __future__ import annotations

from typing import Any

import pytest

from tests.conftest import msg_v03, msg_v10

pytestmark = pytest.mark.req("PROTO-001")

V10 = {
    "send": "SendMessage",
    "stream": "SendStreamingMessage",
    "get": "GetTask",
    "cancel": "CancelTask",
}
V03 = {
    "send": "message/send",
    "stream": "message/stream",
    "get": "tasks/get",
    "cancel": "tasks/cancel",
}


def _task(result: dict[str, Any], version: str) -> dict[str, Any]:
    return result["task"] if version == "1.0" else result


def _state(task: dict[str, Any], version: str) -> str:
    state = task["status"]["state"]
    return (
        state.removeprefix("TASK_STATE_").lower().replace("_", "-") if version == "1.0" else state
    )


@pytest.mark.req("PROTO-002")
@pytest.mark.parametrize("alias", ["echo", "legacy"])
@pytest.mark.parametrize("version", ["1.0", "0.3"])
async def test_send_get_cancel(harness: Any, alias: str, version: str) -> None:
    h = await harness()
    methods, msg = (V10, msg_v10) if version == "1.0" else (V03, msg_v03)
    header = version if version == "1.0" else None  # 0.3 callers send no header

    body = await h.rpc(alias, methods["send"], msg("hello"), version=header)
    task = _task(body["result"], version)
    assert _state(task, version) == "completed"
    if version == "0.3":
        assert task["kind"] == "task"
    texts = [p["text"] for a in task["artifacts"] for p in a["parts"]]
    assert texts == ["echo: hello"]

    got = await h.rpc(alias, methods["get"], {"id": task["id"]}, version=header)
    assert got["result"]["id"] == task["id"]

    held = _task(
        (await h.rpc(alias, methods["send"], msg("hold on"), version=header))["result"], version
    )
    assert _state(held, version) == "input-required"
    canceled = await h.rpc(alias, methods["cancel"], {"id": held["id"]}, version=header)
    assert _state(canceled["result"], version) == "canceled"


@pytest.mark.req("PROTO-003")
@pytest.mark.parametrize("alias", ["echo", "legacy"])
@pytest.mark.parametrize("version", ["1.0", "0.3"])
async def test_streaming(harness: Any, alias: str, version: str) -> None:
    h = await harness()
    methods, msg = (V10, msg_v10) if version == "1.0" else (V03, msg_v03)
    header = version if version == "1.0" else None
    events = await h.stream(alias, methods["stream"], msg("streamed"), version=header)
    results = [e["result"] for e in events if "result" in e]
    assert results, events
    blob = str(results)
    assert "echo: streamed" in blob
    if version == "1.0":
        assert "TASK_STATE_COMPLETED" in blob and "kind" not in results[-1]
    else:
        assert "'completed'" in blob


async def test_unsupported_methods(harness: Any) -> None:
    h = await harness()
    body = await h.rpc("echo", "GetExtendedAgentCard", {})
    assert body["error"]["code"] == -32007
    body = await h.rpc(
        "echo",
        "CreateTaskPushNotificationConfig",
        {"taskId": "t", "url": "https://example.invalid/hook"},
    )
    assert body["error"]["code"] in (-32003, -32602)


@pytest.mark.req("PROTO-003")
@pytest.mark.parametrize("alias", ["echo", "legacy"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("version", ["1.0", "0.3"])
async def test_push_config_inside_send_is_refused(
    harness: Any, alias: str, stream: bool, version: str
) -> None:
    """Otherwise an agent would post task content to an address the caller chose."""
    h = await harness()
    hook = {"url": "https://example.invalid/hook"}
    if version == "1.0":
        params = msg_v10("x") | {"configuration": {"taskPushNotificationConfig": hook}}
    else:
        params = msg_v03("x") | {"configuration": {"pushNotificationConfig": hook}}
    header = version if version == "1.0" else None
    method = (V10 if version == "1.0" else V03)["stream" if stream else "send"]
    if stream:
        (body,) = await h.stream(alias, method, params, version=header)
    else:
        body = await h.rpc(alias, method, params, version=header)
    assert body["error"]["code"] == -32003
    assert not [r for r in h.agents[alias].requests if "content-length" in r]
    event = h.audit.events[-1]
    assert (event.outcome, event.decision) == ("unsupported", "deny")


async def test_unknown_version_rejected(harness: Any) -> None:
    h = await harness()
    body = await h.rpc("echo", "SendMessage", msg_v10("x"), version="9.9")
    assert body["error"]["code"] == -32009
