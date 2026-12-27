"""The chat orchestrator (ADR 0013), offline. The first part runs the whole path: browser API ->
orchestrator -> the real gateway -> the real payment-hold agent -> MCP tools, with scripted models.
The second part replaces the gateway to produce failures and catalogs that are hard to stage."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest
from openai import AsyncOpenAI

from a2agw.registry.manifests import load_registry

from .conftest import CLIENT_IDS, GATEWAY
from .test_payment_hold_agent import HAPPY, World, world  # noqa: F401  (fixture)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agents"))
from chat_orchestrator import tracing  # noqa: E402
from chat_orchestrator.dialogue import Orchestrator, Timing  # noqa: E402
from chat_orchestrator.gateway import GatewayClient  # noqa: E402
from chat_orchestrator.planner import Planner  # noqa: E402
from chat_orchestrator.server import Chat, app_from_env  # noqa: E402
from chat_orchestrator.sign_in import (  # noqa: E402
    LocalSignIn,
    SignInError,
    User,
    user_from_claims,
)

CHAT = "http://localhost:9200"
FAST = Timing(wait_seconds=2.0, poll_first=0.01, poll_max=0.02, agent_retry_pause=0.01)
Doc = dict[str, Any]
Choice = tuple[str, Doc]
ModelFn = Callable[[Doc], Choice]


def delegate(alias: str, task: str) -> Choice:
    return "delegate", {"alias": alias, "task": task}


class Model:
    """A scripted model: a list of choices, or a function that reads the request."""

    def __init__(self) -> None:
        self.requests: list[Doc] = []
        self.script: list[Choice] = []
        self.choose: ModelFn | None = None
        self.down = False

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        if self.down:
            return httpx2.Response(500, json={"error": {"message": "secret-model-host"}})
        name, arguments = self.choose(body) if self.choose else self.script.pop(0)
        call = {"name": name, "arguments": json.dumps(arguments)}
        message = {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "call_1", "type": "function", "function": call}],
        }
        choice = {"index": 0, "message": message, "finish_reason": "tool_calls"}
        head = {"id": "x", "object": "chat.completion", "created": 0, "model": "m"}
        return httpx2.Response(200, json={**head, "choices": [choice]})

    @staticmethod
    def catalog(body: Doc) -> list[Doc]:
        text = next(m["content"] for m in body["messages"] if "Available agents" in m["content"])
        return json.loads(text.split("\n", 1)[1])

    @staticmethod
    def offered(body: Doc) -> set[str]:
        return {t["function"]["name"] for t in body["tools"]}


@dataclass
class Rig:
    chat: Chat
    model: Model
    clients: list[httpx.AsyncClient] = field(default_factory=list[httpx.AsyncClient])

    async def browser(self, sign_in: bool = True) -> Browser:
        http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.chat.app()),
            base_url=CHAT,
            headers={"Origin": CHAT},
        )
        self.clients.append(http)
        if sign_in:
            there = await http.get("/login")
            back = await http.get(there.headers["location"])
            assert back.headers["location"] == "/"
        return Browser(http)


@dataclass
class Browser:
    http: httpx.AsyncClient

    async def new(self) -> str:
        return (await self.http.post("/api/chats", json={})).json()["id"]

    async def post(self, chat: str, text: str, message_id: str | None = None) -> httpx.Response:
        body = {"id": message_id or uuid.uuid4().hex, "text": text}
        return await self.http.post(f"/api/chats/{chat}/messages", json=body)

    async def settled(self, chat: str) -> Doc:
        async with asyncio.timeout(10):
            while True:
                view = (await self.http.get(f"/api/chats/{chat}")).json()
                if view["stage"] is None:
                    return view
                await asyncio.sleep(0.01)

    async def say(self, chat: str, text: str) -> Doc:
        resp = await self.post(chat, text)
        assert resp.status_code == 202, resp.text
        return await self.settled(chat)

    async def retry(self, chat: str) -> Doc:
        resp = await self.http.post(f"/api/chats/{chat}/retry", json={})
        assert resp.status_code == 202, resp.text
        return await self.settled(chat)


RigFactory = Callable[..., Rig]


@pytest.fixture
async def make_rig() -> AsyncIterator[RigFactory]:
    opened: list[Any] = []
    rigs: list[Rig] = []

    def make(gateway_http: httpx.AsyncClient, jwt_text: str = "t", **options: Any) -> Rig:
        model = Model()
        model_http = httpx2.AsyncClient(transport=httpx2.MockTransport(model))
        opened.extend([model_http, gateway_http])
        client = AsyncOpenAI(
            base_url="http://model.test/v1", api_key="x", http_client=model_http, max_retries=0
        )

        async def bearer() -> str:
            return jwt_text

        gateway = GatewayClient(
            GATEWAY, bearer, gateway_http, trace_headers=tracing.headers, list_pause=0.01
        )
        orchestrator = Orchestrator(gateway, Planner(client, "chat"), FAST)
        rig = Rig(Chat(orchestrator, LocalSignIn(), CHAT, **options), model)
        rigs.append(rig)
        return rig

    yield make
    for rig in rigs:
        await rig.chat.stop()
        for c in rig.clients:
            await c.aclose()
    for c in opened:
        await c.aclose()


# ---- the whole path ------------------------------------------------------------------------


@dataclass
class Path_:
    rig: Rig
    world: World
    requests: list[httpx.Request]


@pytest.fixture
async def path(
    world: World,  # noqa: F811
    make_rig: RigFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Path_:
    """The lab registry as merged: the chat is its own caller, allowed to call one agent."""
    monkeypatch.setenv("A2AGW_CALLER_LAB_CHAT_ORCHESTRATOR_CLIENT_ID", CLIENT_IDS["caller-b"])
    # A gateway that lists only agents whose card it has verified checks them once first.
    checker: Any = getattr(world.gw.app.state, "card_checker", None)
    if checker is not None:
        await checker.run_once()
    seen: list[httpx.Request] = []

    async def note(request: httpx.Request) -> None:
        seen.append(request)

    http = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=world.gw.app), event_hooks={"request": [note]}
    )
    return Path_(make_rig(http, world.gw.keys.token(CLIENT_IDS["caller-b"])), world, seen)


@pytest.mark.req("REG-005")
async def test_answer_with_evidence_through_both_gateways(path: Path_) -> None:
    path.rig.model.choose = lambda body: delegate(
        Model.catalog(body)[0]["alias"], "Why is PAY-1042 on hold?"
    )
    path.world.script = list(HAPPY)
    browser = await path.rig.browser()
    chat = await browser.new()
    view = await browser.say(chat, "Why is PAY-1042 on hold?")
    assert view["failure"] is None
    answer = view["messages"][-1]
    assert answer["kind"] == "answer"
    assert answer["agent"] == {"alias": "payment-hold", "name": "Payment-hold analyst"}
    assert "MB-BEN-001" in answer["text"]
    assert answer["evidence"] == [
        {
            "name": "evidence",
            "data": {
                "payment_id": "PAY-1042",
                "status": "held",
                "reason": "BEN_VERIFICATION",
                "policy_id": "MB-BEN-001",
                "policy_version": "1.0",
            },
        }
    ]
    assert [c[0] for c in path.world.tool_calls] == ["get_payment", "get_hold_policy"]
    # Least privilege: the echo agents of the lab are not even visible to the chat.
    assert [a["alias"] for a in Model.catalog(path.rig.model.requests[0])] == ["payment-hold"]
    # One list, no card per agent, one message; then only reads.
    calls = [(r.method, r.url.path) for r in path.requests]
    assert calls[0] == ("GET", "/agents")
    assert set(calls[1:]) == {("POST", "/agents/payment-hold")}
    methods = [json.loads(r.content)["method"] for r in path.requests[1:]]
    assert methods.count("SendMessage") == 1
    assert set(methods[1:]) <= {"GetTask"}


@pytest.mark.req("IDN-003", "OBS-001")
async def test_gateway_sees_the_application_not_the_user_and_one_trace(path: Path_) -> None:
    path.rig.model.script = [delegate("payment-hold", "Why is PAY-1042 on hold?")]
    path.world.script = list(HAPPY)
    browser = await path.rig.browser()
    chat = await browser.new()
    view = await browser.say(chat, "Why is PAY-1042 on hold?")
    trace_id = view["messages"][-1]["trace_id"]
    assert all(r.headers["traceparent"].split("-")[1] == trace_id for r in path.requests)
    assert not any("cookie" in r.headers for r in path.requests)
    calls = [e for e in path.world.audit.events if e.event == "a2a.call"]
    assert calls
    assert {(e.caller, e.user_id, e.trace_id) for e in calls} == {
        ("lab-chat-orchestrator", None, trace_id)
    }


async def test_agent_asks_for_the_payment_then_the_same_task_continues(path: Path_) -> None:
    path.rig.model.script = [
        delegate("payment-hold", "Why is my payment on hold?"),
        ("continue_task", {}),
    ]
    browser = await path.rig.browser()
    chat = await browser.new()
    asked = await browser.say(chat, "Why is my payment on hold?")
    assert asked["messages"][-1]["kind"] == "question"
    assert "Which payment?" in asked["messages"][-1]["text"]
    assert "continue_task" not in Model.offered(path.rig.model.requests[0])

    path.world.script = list(HAPPY)
    done = await browser.say(chat, "PAY-1042")
    assert "continue_task" in Model.offered(path.rig.model.requests[1])
    assert done["messages"][-1]["kind"] == "answer"
    assert done["messages"][-1]["task_id"] == asked["messages"][-1]["task_id"]
    prompt = path.world.model_requests[0]["messages"][1]["content"]
    assert "Why is my payment on hold?" in prompt  # the agent kept the first question


async def test_orchestrator_asks_first_and_the_answer_completes_the_request(path: Path_) -> None:
    path.rig.model.script = [
        ("ask_user", {"question": "Which payment do you mean?"}),
        delegate("payment-hold", "Why is PAY-1042 on hold?"),
    ]
    path.world.script = list(HAPPY)
    browser = await path.rig.browser()
    chat = await browser.new()
    asked = await browser.say(chat, "Why is my payment on hold?")
    assert asked["messages"][-1]["text"] == "Which payment do you mean?"
    assert asked["messages"][-1]["agent"] is None
    done = await browser.say(chat, "PAY-1042")
    assert done["messages"][-1]["kind"] == "answer"
    said = [m["content"] for m in path.rig.model.requests[1]["messages"] if m["role"] != "system"]
    assert said == ["Why is my payment on hold?", "Which payment do you mean?", "PAY-1042"]


async def test_no_suitable_agent_sends_nothing(path: Path_) -> None:
    path.rig.model.script = [("no_agent", {"message": "I can only explain payment holds."})]
    browser = await path.rig.browser()
    view = await browser.say(await browser.new(), "What is the weather?")
    assert view["messages"][-1]["kind"] == "no_agent"
    assert [r.url.path for r in path.requests] == ["/agents"]


# ---- a scripted gateway --------------------------------------------------------------------


def agent(alias: str, description: str, skill: str) -> Doc:
    """One item of the enriched ``GET /agents`` (Collab task 01MAW4CC4TH831BC7D237S7DAT)."""
    return {
        "alias": alias,
        "name": alias.title(),
        "card_url": f"{GATEWAY}/agents/{alias}/.well-known/agent-card.json",
        "description": description,
        "skills": [{"id": "s", "name": skill, "description": description, "tags": ["t"]}],
    }


HOLDS = agent("payment-hold", "Explains why a payment is on hold.", "Explain a payment hold")
CARDS = agent("card-limits", "Shows the limits of a bank card.", "Show card limits")
RATES = agent("fx-rates", "Quotes currency exchange rates.", "Quote an exchange rate")


def task(state: str = "COMPLETED", text: str = "Done.", **extra: Any) -> Doc:
    doc: Doc = {
        "id": "task-1",
        "contextId": "ctx-1",
        "status": {"state": f"TASK_STATE_{state}"},
        **extra,
    }
    if state == "COMPLETED":
        doc["artifacts"] = [{"artifactId": "a", "parts": [{"text": text}]}]
    elif text != "Done.":
        doc["status"]["message"] = {"role": "ROLE_AGENT", "parts": [{"text": text}]}
    return doc


Step = Doc | int | Exception | httpx.Response


class FakeGateway(httpx.AsyncBaseTransport):
    def __init__(self, *agents: Doc) -> None:
        self.agents = list(agents)
        self.sends: list[Step] = []
        self.reads: list[Step] = []
        self.sent: list[tuple[str, Doc]] = []
        self.lists = 0
        self.gate: asyncio.Event | None = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "gw.test"
        if request.method == "GET":
            assert request.url.path == "/agents"
            self.lists += 1
            return httpx.Response(200, json={"agents": self.agents})
        body = json.loads(request.content)
        if body["method"] == "SendMessage":
            self.sent.append((request.url.path.rsplit("/", 1)[1], body["params"]["message"]))
            if self.gate is not None:
                await self.gate.wait()
            step = self.sends.pop(0) if self.sends else task()
            wrap = True
        else:
            step = self.reads.pop(0) if len(self.reads) > 1 else self.reads[0]
            wrap = False
        if isinstance(step, Exception):
            raise step
        if isinstance(step, httpx.Response):
            return step
        if isinstance(step, int):
            return httpx.Response(200, json={"error": {"code": step, "message": "secret-detail"}})
        return httpx.Response(200, json={"result": {"task": step} if wrap else step})


@dataclass
class Fake:
    rig: Rig
    gw: FakeGateway

    async def start(self) -> tuple[Browser, str]:
        browser = await self.rig.browser()
        return browser, await browser.new()


@pytest.fixture
def fake(make_rig: RigFactory) -> Callable[..., Fake]:
    def make(*agents: Doc, **options: Any) -> Fake:
        gw = FakeGateway(*(agents or (CARDS, RATES, HOLDS)))
        return Fake(make_rig(httpx.AsyncClient(transport=gw), **options), gw)

    return make


def by_description(phrase: str, text: str) -> ModelFn:
    """Stands in for a model that understands descriptions: it knows no alias."""

    def choose(body: Doc) -> Choice:
        for item in Model.catalog(body):
            if phrase in item["description"]:
                return delegate(item["alias"], text)
        return "no_agent", {"message": "Nobody can do this."}

    return choose


@pytest.mark.parametrize(
    ("phrase", "expected"),
    [("on hold", "payment-hold"), ("bank card", "card-limits"), ("exchange", "fx-rates")],
)
async def test_the_model_chooses_among_several_agents(
    fake: Callable[..., Fake], phrase: str, expected: str
) -> None:
    f = fake()
    f.rig.model.choose = by_description(phrase, "Please help.")
    browser, chat = await f.start()
    await browser.say(chat, "Please help.")
    assert [alias for alias, _ in f.gw.sent] == [expected]
    offered = f.rig.model.requests[0]["tools"][0]["function"]["parameters"]["properties"]["alias"]
    assert offered["enum"] == ["card-limits", "fx-rates", "payment-hold"]
    shown = {a["alias"]: a for a in Model.catalog(f.rig.model.requests[0])}
    assert shown["fx-rates"]["skills"][0]["name"] == "Quote an exchange rate"
    assert "card_url" not in shown["fx-rates"]


async def test_a_changed_catalog_applies_to_the_next_message(fake: Callable[..., Fake]) -> None:
    """Renamed, removed and added again, with the same running orchestrator."""
    f = fake()
    f.rig.model.choose = by_description("on hold", "Why?")
    browser, chat = await f.start()
    await browser.say(chat, "Why?")
    f.gw.agents = [RATES, {**HOLDS, "alias": "agent-zebra", "name": "Zebra"}]
    await browser.say(chat, "Why?")
    f.gw.agents = [RATES]
    gone = await browser.say(chat, "Why?")
    assert [alias for alias, _ in f.gw.sent] == ["payment-hold", "agent-zebra"]
    assert gone["messages"][-1]["kind"] == "no_agent"
    f.gw.agents = []
    before = len(f.rig.model.requests)
    empty = await browser.say(chat, "Why?")
    assert empty["messages"][-1]["kind"] == "no_agent"
    assert len(f.rig.model.requests) == before  # nothing to choose from: no model call


@pytest.mark.parametrize(
    "bad",
    [
        delegate("made-up", "Why?"),
        delegate("https://evil.test/agent", "Why?"),
        delegate("../admin/v1", "Why?"),
        delegate("payment-hold", "Why is PAY-7777 on hold?"),
        delegate("payment-hold", " "),
        ("continue_task", {}),
        ("open_url", {"url": "https://evil.test"}),
    ],
    ids=["invented", "address", "path", "invented-number", "empty", "no-question", "function"],
)
async def test_an_invalid_choice_is_sent_back_once_then_refused(
    fake: Callable[..., Fake], bad: Choice
) -> None:
    f = fake()
    f.rig.model.script = [bad, bad]
    browser, chat = await f.start()
    view = await browser.say(chat, "Why is it on hold?")
    assert view["failure"]["code"] == "no_valid_choice"
    assert f.gw.sent == []
    f.rig.model.script = [bad, delegate("payment-hold", "Why is it on hold?")]
    assert (await browser.retry(chat))["messages"][-1]["kind"] == "answer"


async def test_an_example_in_a_question_is_not_a_fact(fake: Callable[..., Fake]) -> None:
    f = fake()
    invented = delegate("payment-hold", "Why is PAY-1042 on hold?")
    f.rig.model.script = [delegate("payment-hold", "Why?"), invented, invented]
    f.gw.sends = [task("INPUT_REQUIRED", "Which payment? For example PAY-1042.")]
    browser, chat = await f.start()
    await browser.say(chat, "Why?")
    view = await browser.say(chat, "I do not know the number")
    assert view["failure"]["code"] == "no_valid_choice"
    assert len(f.gw.sent) == 1


async def test_an_agent_blocked_after_the_choice(fake: Callable[..., Fake]) -> None:
    """The gateway decides again on the call: 404 means unknown or not allowed."""
    f = fake()
    f.rig.model.script = [delegate("payment-hold", "Why?")]
    f.gw.sends = [httpx.Response(404, json={"error": "not_found"})]
    browser, chat = await f.start()
    view = await browser.say(chat, "Why?")
    assert (view["failure"]["code"], view["failure"]["retry"]) == ("not_available", "again")


async def test_an_open_question_of_a_removed_agent_is_dropped(fake: Callable[..., Fake]) -> None:
    f = fake()
    f.rig.model.script = [
        delegate("payment-hold", "Why?"),
        ("no_agent", {"message": "Not available any more."}),
    ]
    f.gw.sends = [task("INPUT_REQUIRED", "Which payment?")]
    browser, chat = await f.start()
    await browser.say(chat, "Why?")
    f.gw.agents = [RATES]
    view = await browser.say(chat, "PAY-1042")
    assert "continue_task" not in Model.offered(f.rig.model.requests[1])
    assert view["messages"][-1]["kind"] == "no_agent"
    assert len(f.gw.sent) == 1


async def test_a_question_lost_by_the_agent_becomes_a_new_task(fake: Callable[..., Fake]) -> None:
    """The agent stopped (scale to zero) and forgot its task: nothing ran, so ask it afresh."""
    f = fake()
    f.rig.model.script = [
        delegate("payment-hold", "Why?"),
        ("continue_task", {}),
        delegate("payment-hold", "Why is PAY-1042 on hold?"),
    ]
    f.gw.sends = [task("INPUT_REQUIRED", "Which payment?"), -32001, task()]
    browser, chat = await f.start()
    await browser.say(chat, "Why?")
    view = await browser.say(chat, "PAY-1042")
    assert view["messages"][-1]["kind"] == "answer"
    assert f.gw.sent[1][1]["taskId"] == "task-1"
    assert "taskId" not in f.gw.sent[2][1]


async def test_a_new_task_keeps_the_agents_context(fake: Callable[..., Fake]) -> None:
    f = fake()
    f.rig.model.script = [delegate("payment-hold", "Why?"), delegate("payment-hold", "And now?")]
    browser, chat = await f.start()
    await browser.say(chat, "Why?")
    await browser.say(chat, "And now?")
    assert "contextId" not in f.gw.sent[0][1]
    assert f.gw.sent[1][1]["contextId"] == "ctx-1"
    assert "taskId" not in f.gw.sent[1][1]


# ---- time and failures: never the same work twice ------------------------------------------


@pytest.mark.req("PROTO-005")
async def test_slow_agent_check_reads_the_same_task_again(fake: Callable[..., Fake]) -> None:
    f = fake()
    f.rig.model.script = [delegate("payment-hold", "Why?")]
    f.gw.sends = [task("WORKING")]
    f.gw.reads = [task("WORKING")]
    browser, chat = await f.start()
    view = await browser.say(chat, "Why?")
    assert (view["failure"]["code"], view["failure"]["retry"]) == ("still_running", "check")
    f.gw.reads = [httpx.ReadTimeout("x"), task(text="It is held.")]
    done = await browser.retry(chat)
    assert done["messages"][-1]["text"] == "It is held."
    assert len(f.gw.sent) == 1


@pytest.mark.parametrize(
    ("step", "retry"),
    [
        (httpx.ReadTimeout("x"), "may_repeat"),
        (httpx.RemoteProtocolError("x"), "may_repeat"),
        (httpx.Response(504, text="upstream timeout"), "may_repeat"),
        (-32603, "may_repeat"),
        (-32006, "may_repeat"),
        (httpx.ConnectError("x"), "again"),
        (-32600, "again"),
        (httpx.Response(401, json={}), "again"),
    ],
)
async def test_a_failed_send_is_not_repeated_by_itself(
    fake: Callable[..., Fake], caplog: pytest.LogCaptureFixture, step: Step, retry: str
) -> None:
    caplog.set_level(logging.INFO)
    f = fake()
    f.rig.model.choose = by_description("on hold", "Tell me my-private-question")
    f.gw.sends = [step]
    browser, chat = await f.start()
    view = await browser.say(chat, "Tell me my-private-question")
    assert view["failure"]["retry"] == retry
    assert len(f.gw.sent) == 1
    assert "secret-detail" not in json.dumps(view) + caplog.text
    assert "my-private-question" not in caplog.text
    # The user's decision sends it once more.
    assert (await browser.retry(chat))["messages"][-1]["kind"] == "answer"
    assert len(f.gw.sent) == 2


@pytest.mark.parametrize(
    "refusal",
    [
        httpx.Response(503, json={"error": "agent_unavailable"}),
        httpx.Response(429, json={"error": "rate_limited"}, headers={"Retry-After": "0"}),
    ],
    ids=["cold-agent", "rate"],
)
async def test_only_a_refusal_before_the_agent_is_repeated_once(
    fake: Callable[..., Fake], refusal: httpx.Response
) -> None:
    f = fake()
    f.rig.model.choose = by_description("on hold", "Why?")
    f.gw.sends = [refusal, task()]
    browser, chat = await f.start()
    assert (await browser.say(chat, "Why?"))["messages"][-1]["kind"] == "answer"
    f.gw.sends = [refusal, refusal, task()]
    view = await browser.say(chat, "Why?")
    assert view["failure"]["retry"] == "again"
    assert len(f.gw.sent) == 4


async def test_a_task_the_agent_forgot_while_working(fake: Callable[..., Fake]) -> None:
    f = fake()
    f.rig.model.script = [delegate("payment-hold", "Why?")]
    f.gw.sends, f.gw.reads = [task("WORKING")], [-32001]
    browser, chat = await f.start()
    view = await browser.say(chat, "Why?")
    assert (view["failure"]["code"], view["failure"]["retry"]) == ("task_not_found", "may_repeat")


async def test_the_agents_own_failure_is_its_answer(fake: Callable[..., Fake]) -> None:
    f = fake()
    f.rig.model.script = [delegate("payment-hold", "Why?")]
    f.gw.sends = [task("FAILED", "No record could be read.")]
    browser, chat = await f.start()
    view = await browser.say(chat, "Why?")
    assert view["messages"][-1]["kind"] == "failed"
    assert view["messages"][-1]["text"] == "No record could be read."


async def test_model_outage_is_reported_without_details(
    fake: Callable[..., Fake], caplog: pytest.LogCaptureFixture
) -> None:
    f = fake()
    f.rig.model.down = True
    browser, chat = await f.start()
    view = await browser.say(chat, "Why?")
    assert (view["failure"]["code"], view["failure"]["retry"]) == ("model_unavailable", "again")
    assert "secret-model-host" not in json.dumps(view) + caplog.text


async def test_no_links_or_files_from_an_agent(fake: Callable[..., Fake]) -> None:
    f = fake()
    f.rig.model.script = [delegate("payment-hold", "Why?")]
    parts = [{"text": "See file"}, {"url": "https://evil.test/x", "filename": "x"}]
    f.gw.sends = [task(artifacts=[{"name": "report", "parts": parts}])]
    f.gw.sends[0]["artifacts"] = [{"name": "report", "parts": parts}]  # type: ignore[index]
    browser, chat = await f.start()
    view = await browser.say(chat, "Why?")
    assert "evil.test" not in json.dumps(view)
    assert view["messages"][-1]["evidence"][0]["name"] == "report"


# ---- the browser side ----------------------------------------------------------------------


async def test_a_repeated_click_sends_one_message(fake: Callable[..., Fake]) -> None:
    f = fake()
    f.rig.model.choose = by_description("on hold", "Why?")
    f.gw.gate = asyncio.Event()
    browser, chat = await f.start()
    first = await browser.post(chat, "Why?", "message-0001")
    again = await browser.post(chat, "Why?", "message-0001")
    other = await browser.post(chat, "And?", "message-0002")
    assert (first.status_code, again.status_code, other.status_code) == (202, 202, 409)
    assert (await browser.http.post(f"/api/chats/{chat}/retry", json={})).status_code == 409
    f.gw.gate.set()
    view = await browser.settled(chat)
    assert len(view["messages"]) == 2
    assert len(f.gw.sent) == 1


async def test_sessions_do_not_see_each_other(fake: Callable[..., Fake]) -> None:
    """Even of the same user: a chat belongs to the browser session that made it."""
    f = fake()
    f.rig.model.choose = by_description("on hold", "Why?")
    one, chat = await f.start()
    await one.say(chat, "Why?")
    two = await f.rig.browser()
    assert (await two.http.get("/api/chats")).json() == {"chats": []}
    assert (await two.http.get(f"/api/chats/{chat}")).status_code == 404
    assert (await two.post(chat, "x")).status_code == 404
    assert (await two.http.post(f"/api/chats/{chat}/retry", json={})).status_code == 404
    second = await two.new()
    await two.say(second, "Hello?")
    said = [m["content"] for m in f.rig.model.requests[-1]["messages"] if m["role"] != "system"]
    assert said == ["Hello?"]
    assert "contextId" not in f.gw.sent[-1][1]


async def test_chats_of_one_session_are_separate(fake: Callable[..., Fake]) -> None:
    f = fake()
    f.rig.model.choose = by_description("on hold", "Why?")
    browser, chat = await f.start()
    await browser.say(chat, "Why?")
    await browser.say(await browser.new(), "Hello?")
    said = [m["content"] for m in f.rig.model.requests[-1]["messages"] if m["role"] != "system"]
    assert said == ["Hello?"]


async def test_sign_in_is_required_and_bound_to_the_browser(fake: Callable[..., Fake]) -> None:
    f = fake()
    stranger = await f.rig.browser(sign_in=False)
    for method, url in (("GET", "/api/me"), ("GET", "/api/chats"), ("POST", "/api/chats")):
        assert (await stranger.http.request(method, url, json={})).status_code == 401
    victim = await f.rig.browser(sign_in=False)
    callback = (await victim.http.get("/login")).headers["location"]
    stolen = await stranger.http.get(callback)
    assert stolen.headers["location"] == "/?sign_in=failed"
    assert (await stranger.http.get("/api/me")).status_code == 401
    replay = await victim.http.get(callback)  # the state was used up
    assert replay.headers["location"] == "/?sign_in=failed"


async def test_sign_out_ends_the_session(fake: Callable[..., Fake]) -> None:
    browser = await fake().rig.browser()
    cookie = browser.http.cookies.get("chat")
    assert cookie
    assert (await browser.http.post("/logout", json={})).status_code == 200
    browser.http.cookies.set("chat", cookie, domain="localhost.local")
    assert (await browser.http.get("/api/me")).status_code == 401


async def test_other_sites_cannot_post(fake: Callable[..., Fake]) -> None:
    browser, chat = await fake().start()
    for origin in ("https://evil.test", "null"):
        resp = await browser.http.post(
            f"/api/chats/{chat}/messages",
            json={"id": "message-0001", "text": "x"},
            headers={"Origin": origin},
        )
        assert resp.status_code == 403


@pytest.mark.parametrize(
    "body",
    [
        {"id": "message-0001", "text": ""},
        {"id": "message-0001", "text": "x" * 2001},
        {"id": "message-0001", "text": "x" * 20000},
        {"id": "x", "text": "hi"},
        {"text": "hi"},
        [],
    ],
)
async def test_invalid_messages(fake: Callable[..., Fake], body: Any) -> None:
    browser, chat = await fake().start()
    resp = await browser.http.post(f"/api/chats/{chat}/messages", json=body)
    assert resp.status_code == 400


async def test_turns_per_hour_are_limited_per_user(fake: Callable[..., Fake]) -> None:
    f = fake(turns_per_hour=2)
    f.rig.model.choose = by_description("on hold", "Why?")
    browser, chat = await f.start()
    await browser.say(chat, "Why?")
    other = await f.rig.browser()
    second = await other.new()
    await other.say(second, "Why?")
    assert (await other.post(second, "Why?")).status_code == 429


async def test_page_and_headers(fake: Callable[..., Fake]) -> None:
    browser = await fake().rig.browser(sign_in=False)
    page = await browser.http.get("/")
    assert "default-src 'none'" in page.headers["content-security-policy"]
    assert "<script>" not in page.text
    for asset in ("/static/chat.js", "/static/chat.css"):
        assert (await browser.http.get(asset)).status_code == 200
    script = (await browser.http.get("/static/chat.js")).text
    assert "innerHTML" not in script


def test_claims_must_be_of_this_tenant() -> None:
    assert user_from_claims({"oid": "u", "tid": "t", "name": "N"}, "t") == User("u", "N")
    for claims in ({"oid": "u", "tid": "other"}, {"tid": "t"}, None):
        with pytest.raises(SignInError):
            user_from_claims(claims, "t")


@pytest.mark.parametrize("name", ["CHAT_LOCAL_USER", "A2A_GATEWAY_DEV_TOKEN", "MODEL_API_KEY"])
def test_development_settings_do_not_work_off_localhost(name: str) -> None:
    with pytest.raises(ValueError, match="only for a chat on localhost"):
        app_from_env({"CHAT_PUBLIC_URL": "https://chat.example", name: "1"})


def test_the_orchestrator_is_not_part_of_the_gateway() -> None:
    for source in (ROOT / "agents" / "chat_orchestrator").glob("*.py"):
        text = source.read_text(encoding="utf-8")
        assert "a2agw" not in text.replace("a2agw-", ""), source.name
        assert "payment-hold" not in text or source.name == "dialogue.py", source.name


@pytest.mark.req("AUZ-001")
def test_lab_registry_lets_the_chat_call_one_agent() -> None:
    registry = load_registry(ROOT / "deploy" / "lab" / "registry")
    allowed = {
        a.alias for a in registry.agents.values() if "lab-chat-orchestrator" in a.allowed_callers
    }
    assert allowed == {"payment-hold"}
    assert registry.callers["lab-chat-orchestrator"].agent is None
