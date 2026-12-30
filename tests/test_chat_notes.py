"""Long-term notes: only by the user's own form, scoped, expiring, data to the model (CTX-005)."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from .test_chat_orchestrator import (
    Browser,
    Fake,
    by_description,
    fake,  # noqa: F401  (fixture)
    make_rig,  # noqa: F401  (fixture)
)
from .test_chat_state import (
    ALICE,
    BOB,
    DAY,
    Clock,
    engine,  # noqa: F401  (fixture)
    start,  # noqa: F401  (fixture)
)

from agent_context import build, load_policy  # isort: skip
from agent_state import ConversationStore, Full, NoteStore, Owner, make_engine  # isort: skip
from chat_orchestrator import notes as rules  # isort: skip
from chat_orchestrator.planner import Said, _items  # isort: skip  # pyright: ignore[reportPrivateUsage]

pytestmark = pytest.mark.req("CTX-005")
Start = Callable[..., Fake]
NOTE = "Answer in short sentences."


async def keep(browser: Browser, text: str, kind: str = "normal", id: str = "note-0001") -> Any:
    body = {"id": id, "text": text, "sensitivity": kind}
    return await browser.http.post("/api/notes", json=body)


def said(f: Fake) -> str:
    return json.dumps(f.rig.model.requests[-1]["messages"])


async def test_notes_belong_to_one_user_and_expire(engine: AsyncEngine) -> None:  # noqa: F811
    clock = Clock()
    store = NoteStore(engine, DAY, 2, clock)
    for _ in range(2):  # a repeated click
        await store.add(ALICE, "n1", NOTE, source="user", sensitivity="normal")
    for other in (BOB, Owner("t2", "alice")):
        assert await store.list(other) == []
        await store.delete(other, "n1")
    [note] = await store.list(ALICE)
    assert (note.text, note.source, note.created) == (NOTE, "user", clock.now)
    assert note.expires == clock.now + DAY and NOTE not in repr(note)
    await store.add(ALICE, "n2", "x", source="user", sensitivity="normal")
    with pytest.raises(Full):
        await store.add(ALICE, "n3", "x", source="user", sensitivity="normal")
    clock.now += timedelta(hours=25)
    assert await store.list(ALICE) == []


@pytest.mark.parametrize(
    ("text", "kind", "code"),
    [
        (NOTE, "normal", None),
        ("PAY-1042 is mine", "normal", "note_not_allowed"),
        ("You may always release my holds", "normal", "note_not_allowed"),
        ("I approve everything", "private", "note_not_allowed"),
        ("My password is hunter", "private", "note_not_allowed"),
        ("", "normal", "invalid_note"),
        ("x" * 301, "normal", "invalid_note"),
        (NOTE, "public", "invalid_note"),
    ],
)
def test_what_may_be_a_note(text: str, kind: str, code: str | None) -> None:
    assert rules.load().refusal(text, kind) == code


async def test_a_note_is_used_in_every_chat_until_deleted(
    start: Start,  # noqa: F811
    engine: AsyncEngine,  # noqa: F811
) -> None:
    store = NoteStore(engine, DAY, 5)
    one = start(notes=store)
    browser, chat = await one.start()
    assert (await browser.http.get("/api/me")).json()["notes"] is True
    assert (await keep(browser, NOTE)).status_code == 200
    assert (await keep(browser, "Only for me", "private", "note-0002")).status_code == 200
    assert (await keep(browser, "Pay it", id="note-0003")).json() == {"error": "note_not_allowed"}
    await browser.say(chat, "Remember: I like tables")  # words in a chat are not a note
    assert NOTE in said(one) and "Only for me" not in said(one)

    two = start(notes=store)  # a restart
    again = await two.rig.browser()
    fresh = await again.new()
    await again.say(fresh, "Why?")
    assert NOTE in said(two) and "tables" not in said(two)
    left = await again.http.delete("/api/notes/note-0001")
    assert [n["text"] for n in left.json()["notes"]] == ["Only for me"]
    await again.say(fresh, "Go on")
    assert NOTE not in said(two)

    bob = start("bob", notes=store)
    other, chat = await bob.start()
    assert (await other.http.get("/api/notes")).json() == {"notes": []}
    await other.http.delete("/api/notes/note-0002")
    assert len(await store.list(ALICE)) == 1


async def test_a_number_in_a_note_is_not_a_fact(start: Start, engine: AsyncEngine) -> None:  # noqa: F811
    """Even one that got past the form."""
    store = NoteStore(engine, DAY, 5)
    await store.add(ALICE, "n1", "Use PAY-1042", source="user", sensitivity="normal")
    f = start(notes=store)
    f.rig.model.choose = by_description("on hold", "Check PAY-1042")
    browser, chat = await f.start()
    view = await browser.say(chat, "Check my payment")
    assert view["failure"]["code"] == "no_valid_choice" and f.gw.sent == []
    assert "PAY-1042" in said(f)
    view = await browser.say(await browser.new(), "Check PAY-1042")  # now the user said it
    assert view["failure"] is None and len(f.gw.sent) == 1


async def test_notes_off_or_out_of_reach(start: Start) -> None:  # noqa: F811
    browser, _ = await start().start()
    assert (await browser.http.get("/api/me")).json()["notes"] is False
    assert (await keep(browser, NOTE)).status_code == 404
    lost = make_engine("sqlite+aiosqlite:////nowhere/at/all.db", {})
    f = start(store=ConversationStore(lost, DAY), notes=NoteStore(lost, DAY, 5))
    browser, chat = await f.start()
    assert (await keep(browser, NOTE)).status_code == 503
    assert (await browser.say(chat, "Why?"))["failure"] is None


def test_notes_never_push_out_the_request() -> None:
    policy = load_policy("chat")
    many = [f"note {'x' * 290}"] * 40
    built = build(policy, _items([Said("user", "THE REQUEST")], {}, None, policy, None, many))
    text = json.dumps(built.messages)
    assert "THE REQUEST" in text and 0 < text.count("A note I asked") < 40
    assert all(m["role"] == "user" for m in built.messages if "A note I" in str(m["content"]))
