"""The managed-context part of ``e2e_multi_hop.py`` (ADR 0017): the chat's own web server with a
database, in front of the same gateways and agents. Two users at once, a restart, a small window,
a lost database and a demanded budget. Only the chat's model and Entra are stand-ins."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import sqlalchemy as sa

URL = "http://localhost:9999"
LIMIT = "Answer without amounts."
FIRST = f"Why is PAY-1042 on hold? {LIMIT}"
AGAIN = "Tell me once more why PAY-1042 is held"
NOTE = "Answer in short sentences."
PRIVATE = "Only for my eyes."
FINDINGS = ("BEN_VER", "Fraud check", "MB-BEN")


class SignInAs:
    def __init__(self, user: Any) -> None:
        self.user = user

    async def begin(self, redirect_uri: str) -> tuple[str, str, dict[str, Any]]:
        return f"{redirect_uri}?state=s", "s", {}

    async def finish(self, flow: dict[str, Any], query: dict[str, str]) -> Any:
        return self.user


async def managed_context(
    gateway: str,
    model_url: str,
    requests: list[dict[str, Any]],
    token_of: Callable[[str], str],
    alice: str,
    bob: str,
    held: dict[str, list[dict[str, str]]],
    database: str,
    checks: Any,
) -> None:
    from agent_state import ConversationStore, NoteStore, make_engine, upgrade
    from chat_orchestrator.dialogue import Orchestrator
    from chat_orchestrator.gateway import GatewayClient, user_token
    from chat_orchestrator.planner import Planner
    from chat_orchestrator.server import Chat, Keeping
    from chat_orchestrator.sign_in import User
    from openai import AsyncOpenAI

    engine = make_engine(database, {})
    await upgrade(engine)
    opened: list[Any] = [engine]

    def server(name: str, engine: Any = engine, change: Callable[[Any], Any] | None = None) -> Chat:
        """One chat process. A new one has nothing in memory."""
        http = httpx.AsyncClient(timeout=120)
        model = AsyncOpenAI(base_url=model_url, api_key="x")
        opened.extend([http, model])
        planner = Planner(model, "m")
        if change:
            planner._policy = change(planner._policy)
        day = timedelta(hours=24)
        keeping = Keeping(ConversationStore(engine, day), "tenant", notes=NoteStore(engine, day, 5))
        orchestrator = Orchestrator(GatewayClient(gateway, user_token, http), planner)
        user = User(name, "someone", token_of(name))
        return Chat(orchestrator, SignInAs(user), URL, keeping=keeping)

    async def browser(chat: Chat) -> httpx.AsyncClient:
        http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=chat.app()), base_url=URL, headers={"Origin": URL}
        )
        opened.append(http)
        there = await http.get("/login")
        await http.get(there.headers["location"])
        return http

    async def new(http: httpx.AsyncClient) -> str:
        return (await http.post("/api/chats", json={})).json()["id"]

    async def say(http: httpx.AsyncClient, chat: str, text: str) -> dict[str, Any]:
        body = {"id": uuid.uuid4().hex, "text": text}
        sent = await http.post(f"/api/chats/{chat}/messages", json=body)
        assert sent.status_code == 202, sent.text
        async with asyncio.timeout(90):
            while True:  # the page polls too
                view = (await http.get(f"/api/chats/{chat}")).json()
                if view["stage"] is None:
                    return view
                await asyncio.sleep(0.1)

    def calls() -> dict[str, int]:
        return {alias: len(seen) for alias, seen in held.items()}

    def reviewed(view: dict[str, Any]) -> bool:
        return view["failure"] is None and all(f in view["messages"][-1]["text"] for f in FINDINGS)

    def clean(since: int) -> bool:
        return not any(f in json.dumps(requests[since:]) for f in FINDINGS)

    try:
        one = server(alice)
        a, b = await browser(one), await browser(server(bob))
        for id, text, kind in (("note-0001", NOTE, "normal"), ("note-0002", PRIVATE, "private")):
            body = {"id": id, "text": text, "sensitivity": kind}
            assert (await a.post("/api/notes", json=body)).status_code == 200
        chat, bobs = await new(a), await new(b)
        mine, theirs = await asyncio.gather(say(a, chat, FIRST), say(b, bobs, FIRST))
        checks.add("Context: Alice and Bob ask at the same time; Alice is answered", reviewed(mine))
        checks.add(
            "Context: Bob gets nothing of it", not any(f in json.dumps(theirs) for f in FINDINGS)
        )
        asked = [json.dumps(r) for r in requests]
        checks.add(
            "Context: Alice's note reaches only her request, her private note none",
            sum(NOTE in r for r in asked) == 1 and not any(PRIVATE in r for r in asked),
        )

        before, since = calls(), len(requests)
        view = await say(a, chat, AGAIN)
        checks.add(
            "Context: a follow-up is a new review by all agents",
            reviewed(view) and all(n == before[k] + 1 for k, n in calls().items()),
        )
        checks.add("Context: the model never sees the earlier review", clean(since))

        async with engine.begin() as db:
            rows = (await db.execute(sa.text("SELECT state FROM agent_conversations"))).all()
        stored = json.dumps([str(r.state) for r in rows])
        grants = [h["a2a-gateway-grant"] for seen in held.values() for h in seen]
        checks.add(
            "Context: the database has the question, no findings, grants or tokens",
            LIMIT in stored and not any(x in stored for x in (*FINDINGS, "eyJ", *grants)),
        )

        found = [x for x in (*FINDINGS, "eyJ") if x in stored]
        print(f"      in the database: {found}, grants: {any(g in stored for g in grants)}")

        await one.stop()
        since = len(requests)
        a2 = await browser(server(alice))
        listed = (await a2.get("/api/chats")).json()["chats"]
        old = (await a2.get(f"/api/chats/{chat}")).json()
        checks.add(
            "Context: after a restart Alice finds her chat, without the review's content",
            [c["id"] for c in listed] == [chat]
            and old["messages"][0]["text"] == FIRST
            and not any(f in json.dumps(old) for f in FINDINGS),
        )
        view = await say(a2, chat, AGAIN)
        asked = [json.dumps(requests[since:])]
        checks.add(
            "Context: she goes on; the model gets her first question and limit",
            reviewed(view) and LIMIT in asked[0] and clean(since),
        )
        b2 = await browser(server(bob))
        checks.add(
            "Context: Bob cannot open or delete her chat",
            (await b2.get(f"/api/chats/{chat}")).status_code == 404
            and (await b2.delete(f"/api/chats/{chat}")).status_code == 404,
        )
        stale = await say(a, chat, AGAIN)
        checks.add(
            "Context: her old window is told that the chat went on elsewhere",
            stale["failure"] is not None and stale["failure"]["code"] == "chat_changed",
        )

        def small(policy: Any) -> Any:
            sections = {**policy.sections, "history": 200, "pinned": 200, "summary": 300}
            compaction = replace(policy.compaction, enabled=True, keep_recent=2)
            return replace(policy, sections=sections, compaction=compaction)

        a3 = await browser(server(alice, change=small))
        for _ in range(3):
            since = len(requests)
            view = await say(a3, chat, AGAIN)
        last = json.dumps([r for r in requests[since:] if r.get("tools")])
        summaries = [r for r in requests if not r.get("tools")]
        checks.add(
            "Context: in a small window the limit stays, older turns are left out or summarized",
            reviewed(view) and LIMIT in last and last.count(AGAIN) < 5 and clean(since),
        )
        print(
            f"      summary calls: {len(summaries)}; answered: {reviewed(view)}; limit: {LIMIT in last};"
            f" repeated question: {last.count(AGAIN)}; clean: {clean(since)}"
        )

        lost = make_engine("sqlite+aiosqlite:////nowhere/at/all.db", {})
        opened.append(lost)
        a4 = await browser(server(alice, lost))
        view = await say(a4, await new(a4), FIRST)
        checks.add("Context: without the database the chat still answers", reviewed(view))

        before, since = calls(), len(requests)
        a5 = await browser(server(alice, change=lambda p: replace(p, budget_required=True)))
        view = await say(a5, await new(a5), FIRST)
        checks.add(
            "Context: a demanded budget that is missing stops before the model and the agents",
            view["failure"]["code"] == "budget_exceeded"
            and calls() == before
            and len(requests) == since,
        )
    finally:
        for thing in reversed(opened):
            for name in ("aclose", "close", "dispose"):
                if closing := getattr(thing, name, None):
                    await closing()
                    break


def database_in(folder: Path) -> str:
    return f"sqlite+aiosqlite:///{(folder / 'chat.db').as_posix()}"
