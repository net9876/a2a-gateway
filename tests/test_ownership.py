"""Acceptance 3: caller B cannot reach caller A's tasks or contexts (TSK-002, TSK-003)."""

from __future__ import annotations

from typing import Any

import pytest

from tests.conftest import msg_v03, msg_v10

pytestmark = pytest.mark.req("TSK-002")


async def _held_task(h: Any) -> dict[str, Any]:
    body = await h.rpc("echo", "SendMessage", msg_v10("hold this"), caller="caller-a")
    return body["result"]["task"]


async def test_other_caller_cannot_get_cancel_or_subscribe(harness: Any) -> None:
    h = await harness()
    task = await _held_task(h)
    for method in ("GetTask", "CancelTask"):
        body = await h.rpc("echo", method, {"id": task["id"]}, caller="caller-b")
        assert body["error"]["code"] == -32001, method
    events = await h.stream("echo", "SubscribeToTask", {"id": task["id"]}, caller="caller-b")
    assert events[0]["error"]["code"] == -32001
    # The owner still can.
    body = await h.rpc("echo", "GetTask", {"id": task["id"]}, caller="caller-a")
    assert body["result"]["id"] == task["id"]


async def test_not_found_is_identical_to_unknown_task(harness: Any) -> None:
    h = await harness()
    task = await _held_task(h)
    other = await h.rpc("echo", "GetTask", {"id": task["id"]}, caller="caller-b")
    unknown = await h.rpc("echo", "GetTask", {"id": "does-not-exist"}, caller="caller-b")
    assert other["error"] == unknown["error"]


async def test_task_is_bound_to_its_alias(harness: Any) -> None:
    h = await harness()
    task = await _held_task(h)
    body = await h.rpc("legacy", "GetTask", {"id": task["id"]}, caller="caller-a")
    assert body["error"]["code"] == -32001


@pytest.mark.req("TSK-003")
async def test_other_caller_cannot_continue_task_or_context(harness: Any) -> None:
    h = await harness()
    task = await _held_task(h)
    calls_before = len(h.agents["echo"].authorization)
    by_task = await h.rpc(
        "echo",
        "SendMessage",
        msg_v10("hijack", taskId=task["id"], contextId=task["contextId"]),
        caller="caller-b",
    )
    assert by_task["error"]["code"] == -32001
    by_ctx = await h.rpc(
        "echo",
        "message/send",
        msg_v03("hijack", contextId=task["contextId"]),
        caller="caller-b",
        version=None,
    )
    assert by_ctx["error"]["code"] == -32001
    assert len(h.agents["echo"].authorization) == calls_before  # never reached the agent


@pytest.mark.req("TSK-003")
async def test_owner_can_continue_its_task(harness: Any) -> None:
    h = await harness()
    task = await _held_task(h)
    body = await h.rpc(
        "echo",
        "SendMessage",
        msg_v10("done now", taskId=task["id"], contextId=task["contextId"]),
        caller="caller-a",
    )
    assert body["result"]["task"]["status"]["state"] == "TASK_STATE_COMPLETED"


async def test_ownership_spans_protocol_versions(harness: Any) -> None:
    h = await harness()
    task = await _held_task(h)  # created over 1.0
    body = await h.rpc("echo", "tasks/get", {"id": task["id"]}, caller="caller-a", version=None)
    assert body["result"]["kind"] == "task"
    body = await h.rpc("echo", "tasks/get", {"id": task["id"]}, caller="caller-b", version=None)
    assert body["error"]["code"] == -32001
