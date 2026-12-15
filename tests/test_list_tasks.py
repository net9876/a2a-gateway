"""ListTasks through the gateway: only the caller's tasks, paged by the gateway (TSK-005)."""

from __future__ import annotations

from typing import Any

import pytest

from tests.conftest import msg_v10

pytestmark = pytest.mark.req("TSK-005")


async def _send(h: Any, text: str, caller: str = "caller-a", **ids: str) -> dict[str, Any]:
    return (await h.rpc("echo", "SendMessage", msg_v10(text, **ids), caller=caller))["result"][
        "task"
    ]


async def test_lists_only_own_tasks_for_the_alias(harness: Any) -> None:
    h = await harness()
    mine = [await _send(h, f"m{i}") for i in range(3)]
    await _send(h, "theirs", caller="caller-b")
    await h.rpc("legacy", "SendMessage", msg_v10("other alias"))

    body = await h.rpc("echo", "ListTasks", {})
    res = body["result"]
    assert [t["id"] for t in res["tasks"]] == [t["id"] for t in reversed(mine)]
    assert res["totalSize"] == 3
    assert "nextPageToken" not in res or not res["nextPageToken"]
    assert all("artifacts" not in t for t in res["tasks"])  # includeArtifacts defaults to false

    theirs = (await h.rpc("echo", "ListTasks", {}, caller="caller-b"))["result"]
    assert len(theirs["tasks"]) == 1 and theirs["tasks"][0]["id"] not in {t["id"] for t in mine}


async def test_paging_and_filters(harness: Any) -> None:
    h = await harness()
    first = await _send(h, "hold a")  # input-required
    await _send(h, "done b", contextId=first["contextId"])  # completed, same context
    await _send(h, "done c")

    p1 = (await h.rpc("echo", "ListTasks", {"pageSize": 2}))["result"]
    assert len(p1["tasks"]) == 2 and p1["nextPageToken"]
    p2 = (await h.rpc("echo", "ListTasks", {"pageSize": 2, "pageToken": p1["nextPageToken"]}))[
        "result"
    ]
    assert [t["id"] for t in p2["tasks"]] == [first["id"]]

    held = (await h.rpc("echo", "ListTasks", {"status": "TASK_STATE_INPUT_REQUIRED"}))["result"]
    assert [t["id"] for t in held["tasks"]] == [first["id"]]

    ctx = (await h.rpc("echo", "ListTasks", {"contextId": first["contextId"]}))["result"]
    assert len(ctx["tasks"]) == 2

    full = (await h.rpc("echo", "ListTasks", {"includeArtifacts": True}))["result"]
    assert any(t.get("artifacts") for t in full["tasks"])


async def test_bad_page_token(harness: Any) -> None:
    h = await harness()
    body = await h.rpc("echo", "ListTasks", {"pageToken": "%%%"})
    assert body["error"]["code"] == -32602


async def test_works_with_sql_store(harness: Any, tmp_path: Any) -> None:
    from a2agw.store.db import make_engine, upgrade
    from a2agw.tasks.sql import SqlOwnershipStore

    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path / 'gw.db'}")
    await upgrade(engine)
    h = await harness(ownership=SqlOwnershipStore(engine))
    task = await _send(h, "hold sql")
    assert (await h.rpc("echo", "GetTask", {"id": task["id"]}, caller="caller-b"))["error"][
        "code"
    ] == -32001
    listed = (await h.rpc("echo", "ListTasks", {}))["result"]
    assert [t["id"] for t in listed["tasks"]] == [task["id"]]
    await engine.dispose()
