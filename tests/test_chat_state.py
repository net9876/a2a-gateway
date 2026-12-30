"""Chats that survive a restart: owner, version, expiry, and what is never written (CTX-005)."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine

from .test_chat_orchestrator import (
    Fake,
    by_description,
    fake,  # noqa: F401  (fixture)
    make_rig,  # noqa: F401  (fixture)
    task,
)

# After the import above, which puts agents/ on the path.
from agent_context import Summary, load_policy  # isort: skip
from agent_state import (  # isort: skip
    Conflict,
    ConversationStore,
    Owner,
    Unavailable,
    make_engine,
    upgrade,
)
from chat_orchestrator import saved  # isort: skip
from chat_orchestrator.dialogue import Conversation, Message, OpenTask  # isort: skip
from chat_orchestrator.server import Keeping  # isort: skip
from chat_orchestrator.sign_in import User  # isort: skip

pytestmark = pytest.mark.req("CTX-005")
DAY = timedelta(hours=24)
ALICE, BOB = Owner("t1", "alice"), Owner("t1", "bob")
ANSWER = "The beneficiary was not verified."


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2030, 1, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
async def engine(tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    url = os.environ.get("A2AGW_TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path / 's.db'}"
    made = make_engine(url, {})
    async with made.begin() as db:
        for table in ("agent_conversations", "agent_notes", "agent_state_version"):
            await db.execute(sa.text(f"DROP TABLE IF EXISTS {table}"))
    await upgrade(made)
    yield made
    await made.dispose()


async def everything(engine: AsyncEngine) -> str:
    async with engine.begin() as db:
        rows = (await db.execute(sa.text("SELECT * FROM agent_conversations"))).all()
    return json.dumps([[str(v) for v in r] for r in rows])


# ---- the store -----------------------------------------------------------------------------


async def test_an_id_alone_finds_nothing(engine: AsyncEngine) -> None:
    store = ConversationStore(engine, DAY)
    await store.save(ALICE, "c1", {"x": 1}, version=0, write="w1")
    for other in (BOB, Owner("t2", "alice")):
        assert await store.load(other, 10) == [] and await store.get(other, "c1") is None
        await store.delete(other, "c1")
        await store.save(other, "c1", {"x": "theirs"}, version=0, write="w2")  # their own row
        with pytest.raises(Conflict):
            await store.save(other, "c1", {}, version=7, write="w3")
    found = await store.get(ALICE, "c1")
    assert found is not None and (found.state, found.version) == ({"x": 1}, 1)


async def test_writers_do_not_overwrite_each_other(engine: AsyncEngine) -> None:
    store = ConversationStore(engine, DAY)
    assert await store.save(ALICE, "c1", {"x": 1}, version=0, write="w1") == 1
    assert await store.save(ALICE, "c1", {"x": 1}, version=0, write="w1") == 1  # repeated
    assert await store.save(ALICE, "c1", {"x": 2}, version=1, write="w2") == 2
    with pytest.raises(Conflict):
        await store.save(ALICE, "c1", {"x": 3}, version=1, write="w3")
    # The writer of w2 never heard back; it may go on from there.
    assert await store.save(ALICE, "c1", {"x": 4}, version=1, write="w4", unsure="w2") == 3
    await store.delete(ALICE, "c1")
    with pytest.raises(Conflict):  # a deleted chat does not come back
        await store.save(ALICE, "c1", {"x": 5}, version=3, write="w5")


async def test_rows_expire(engine: AsyncEngine) -> None:
    clock = Clock()
    store = ConversationStore(engine, DAY, clock)
    await store.save(ALICE, "old", {}, version=0, write="w1")
    clock.now += timedelta(hours=23)
    await store.save(ALICE, "new", {}, version=0, write="w2")
    clock.now += timedelta(hours=2)
    assert await store.get(ALICE, "old") is None
    assert [s.id for s in await store.load(BOB, 10)] == []  # anybody's read cleans up
    assert "old" not in await everything(engine)
    assert [s.id for s in await store.load(ALICE, 10)] == ["new"]


async def test_the_migration_can_be_undone(engine: AsyncEngine) -> None:
    await upgrade(engine, "base")
    with pytest.raises(Unavailable):
        await ConversationStore(engine, DAY).load(ALICE, 1)
    await upgrade(engine)
    assert await ConversationStore(engine, DAY).load(ALICE, 1) == []


# ---- what is written -----------------------------------------------------------------------


def full_chat() -> Conversation:
    agent = {"alias": "a", "name": "A"}
    data = ({"data": {"payment_id": "PAY-1042"}},)
    chat = Conversation(
        messages=[
            Message("user", "Why is PAY-1042 held? Do not release it."),
            Message("assistant", "PLAIN", kind="answer", agent=agent, evidence=data, task_id="t"),
            Message("user", "Go on"),
            Message("assistant", "GUARDED", kind="answer", agent=agent, authorized="x on PAY-1042"),
        ],
        waiting_for_user=OpenTask("a", "A", "t2", None, "ASKED", grant="GRANT", subject="x"),
    )
    chat.memo.summary = Summary("SUMMARY", 2)
    return chat


@pytest.mark.req("CTX-004", "IDN-004")
@pytest.mark.parametrize("answers", [False, True])
def test_what_is_saved(answers: bool) -> None:
    chat = full_chat()
    state = json.loads(json.dumps(saved.dump(chat, load_policy("chat"), save_answers=answers)))
    text = json.dumps(state)
    assert not any(x in text for x in ("GUARDED", "GRANT", "ASKED"))
    assert ("PLAIN" in text, "SUMMARY" in text) == (answers, answers)
    assert state["constraints"] == [chat.messages[0].id]
    back = saved.restore(chat.id, 4, state)
    assert [m.text for m in back.messages if m.role == "user"] == [
        "Why is PAY-1042 held? Do not release it.",
        "Go on",
    ]
    assert back.messages[3].text == saved.NOT_SAVED
    assert back.messages[3].authorized == "x on PAY-1042"
    assert (back.version, back.waiting_for_user, back.failure) == (4, None, None)


def test_an_unknown_document_is_refused() -> None:
    with pytest.raises(ValueError, match="schema"):
        saved.restore("c", 1, {"schema": "conversation-state/9"})


# ---- the chat ------------------------------------------------------------------------------


class SignInAs:
    def __init__(self, user: str) -> None:
        self.user = user

    async def begin(self, redirect_uri: str) -> tuple[str, str, dict[str, Any]]:
        return f"{redirect_uri}?state=s", "s", {}

    async def finish(self, flow: dict[str, Any], query: dict[str, str]) -> User:
        return User(self.user, self.user)


Start = Callable[..., Fake]


@pytest.fixture
def start(fake: Start, engine: AsyncEngine) -> Start:  # noqa: F811
    """A chat process on the same database; calling it again is a restart."""

    def make(user: str = "alice", store: Any = None, notes: Any = None) -> Fake:
        keeping = Keeping(store or ConversationStore(engine, DAY), "t1", notes=notes)
        f = fake(keeping=keeping)
        f.rig.chat._sign_in = SignInAs(user)  # pyright: ignore[reportPrivateUsage]
        f.rig.model.choose = by_description("on hold", "Why?")
        return f

    return make


async def test_a_chat_goes_on_after_a_restart(start: Start, engine: AsyncEngine) -> None:
    one = start()
    one.gw.sends = [task(text=ANSWER)]
    browser, chat = await one.start()
    assert (await browser.say(chat, "Why is PAY-1042 on hold?"))["messages"][-1]["text"] == ANSWER
    await one.rig.chat.stop()
    assert ANSWER not in await everything(engine)

    two = start()
    again = await two.rig.browser()
    [listed] = (await again.http.get("/api/chats")).json()["chats"]
    assert listed["id"] == chat
    view = await again.settled(chat)
    assert [m["text"] for m in view["messages"]] == ["Why is PAY-1042 on hold?", saved.NOT_SAVED]
    await again.say(chat, "Go on")
    sent = json.dumps(two.rig.model.requests[-1]["messages"])
    assert "Why is PAY-1042 on hold?" in sent and ANSWER not in sent

    other = await start("bob").rig.browser()
    assert (await other.http.get("/api/chats")).json() == {"chats": []}
    assert (await other.http.get(f"/api/chats/{chat}")).status_code == 404
    assert (await other.http.delete(f"/api/chats/{chat}")).status_code == 404


async def test_two_windows_cannot_run_the_same_chat(start: Start) -> None:
    one, two = start(), start()
    browser, chat = await one.start()
    await browser.say(chat, "First")
    second = await two.rig.browser()
    await second.say(chat, "From the second window")
    calls = len(one.gw.sent)
    view = await browser.say(chat, "From the first window")
    assert view["failure"]["code"] == "chat_changed" and len(one.gw.sent) == calls
    assert [m["text"] for m in view["messages"] if m["role"] == "user"] == [
        "First",
        "From the second window",
    ]
    assert (await browser.retry(chat))["failure"] is None and len(one.gw.sent) == calls
    assert (await browser.say(chat, "Again"))["failure"] is None


async def test_a_turn_ends_only_when_it_is_saved(start: Start, engine: AsyncEngine) -> None:
    """Otherwise a window opened in between reads the older state."""

    class Slow(ConversationStore):
        gate, waiting = asyncio.Event(), asyncio.Event()
        writes = 0

        async def save(self, *args: Any, **kwargs: Any) -> int:
            self.writes += 1
            if self.writes == 2:  # after the turn
                self.waiting.set()
                await self.gate.wait()
            return await super().save(*args, **kwargs)

    store = Slow(engine, DAY)
    one = start(store=store)
    browser, chat = await one.start()
    await browser.post(chat, "First")
    async with asyncio.timeout(10):
        await store.waiting.wait()
    view = (await browser.http.get(f"/api/chats/{chat}")).json()
    assert view["stage"] == "saving"
    assert len(view["messages"]) == 2  # the answer is already shown
    assert (await browser.post(chat, "Second")).json() == {"error": "busy"}
    store.gate.set()
    await browser.settled(chat)
    found = await store.get(ALICE, chat)
    assert found is not None and found.version == 2


async def test_a_deleted_chat_is_gone(start: Start, engine: AsyncEngine) -> None:
    one = start()
    browser, chat = await one.start()
    await browser.say(chat, "Remove this")
    wrong = await browser.http.delete(f"/api/chats/{chat}", headers={"Origin": "https://evil"})
    assert wrong.status_code == 403
    assert (await browser.http.delete(f"/api/chats/{chat}")).status_code == 200
    assert (await browser.http.get(f"/api/chats/{chat}")).status_code == 404
    assert "Remove this" not in await everything(engine)


async def test_a_restart_during_a_turn_is_shown(start: Start, engine: AsyncEngine) -> None:
    chat = Conversation(messages=[Message("user", "Why?")])
    state = saved.dump(chat, load_policy("chat"), save_answers=False)
    await ConversationStore(engine, DAY).save(ALICE, chat.id, state, version=0, write="w")
    view = await (await start().rig.browser()).settled(chat.id)
    assert (view["failure"]["code"], view["failure"]["retry"]) == ("interrupted", "may_repeat")


async def test_without_the_database_the_chat_goes_on(
    start: Start, caplog: pytest.LogCaptureFixture
) -> None:
    down = ConversationStore(make_engine("sqlite+aiosqlite:////nowhere/at/all.db", {}), DAY)
    f = start(store=down)
    browser, chat = await f.start()
    assert (await browser.say(chat, "Private words"))["failure"] is None
    assert (await browser.http.delete(f"/api/chats/{chat}")).status_code == 503
    assert "could not be saved" in caplog.text and "Private words" not in caplog.text


def test_the_state_library_stands_alone() -> None:
    root = Path(__file__).resolve().parents[1] / "agents" / "agent_state"
    for source in root.rglob("*.py"):
        text = source.read_text(encoding="utf-8")
        assert "import a2agw" not in text and "from a2agw" not in text, source.name
