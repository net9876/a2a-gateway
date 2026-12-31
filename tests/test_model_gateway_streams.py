"""Streaming, embeddings, and the same contract checks for both provider adapters."""

from __future__ import annotations

import base64
import json
import struct
from collections.abc import AsyncIterator, Callable
from typing import Any

import anyio
import httpx
import pytest
from openai import APIError, AsyncOpenAI

from modelgw.providers.base import ProviderError
from modelgw.providers.bedrock import Bedrock, BedrockFailure, to_converse
from tests.test_model_gateway import AUDIENCE, CALL, SECRET, TOOL, Gateway, Make
from tests.test_model_gateway import make as make  # pytest fixture

USAGE = {"prompt_tokens": 1000, "completion_tokens": 100}


def _chunk(delta: dict[str, Any] | None = None, finish: str | None = None, **more: Any) -> Any:
    choices = [] if delta is None else [{"index": 0, "delta": delta, "finish_reason": finish}]
    return {"id": "x", "model": "fixture-small-1", "choices": choices, "usage": None, **more}


class Lines(httpx.AsyncByteStream):
    """A provider stream. ``then`` runs after the last piece."""

    def __init__(self, pieces: list[Any], then: Callable[[], Any] | None = None) -> None:
        self.pieces, self.then, self.closed = pieces, then, False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for piece in self.pieces:
            text = piece if isinstance(piece, str) else json.dumps(piece)
            yield f"data: {text}\n\n".encode()
        if self.then is not None:
            await self.then()

    async def aclose(self) -> None:
        self.closed = True


TEXT = [
    _chunk(model="", prompt_filter_results=[]),
    _chunk({"role": "assistant", "content": ""}),
    _chunk({"content": "Hel"}),
    _chunk({"content": "lo"}),
    _chunk({}, "stop"),
    _chunk(usage=USAGE),
]


def _answers(g: Gateway, lines: Lines) -> Lines:
    g.provider.fail = lambda: httpx.Response(200, stream=lines)
    return lines


async def _events(g: Gateway, **fields: Any) -> tuple[int, list[Any]]:
    body = {"model": "standard", "messages": [{"role": "user", "content": SECRET}], "stream": True}
    resp = await g.http.post("/v1/chat/completions", json={**body, **fields}, headers=g.headers())
    if "event-stream" not in resp.headers["content-type"]:
        return resp.status_code, [resp.json()]
    lines = [x.removeprefix("data: ") for x in resp.text.split("\n\n") if x]
    return resp.status_code, [x if x == "[DONE]" else json.loads(x) for x in lines]


def _text(events: list[Any]) -> str:
    parts = [c["delta"].get("content") or "" for e in events[:-1] for c in e.get("choices", [])]
    return "".join(parts)


@pytest.mark.req("MGW-003", "MGW-025")
async def test_a_stream_ends_with_usage_and_decision(make: Make) -> None:
    g = make()
    lines = _answers(g, Lines([*TEXT, "[DONE]"]))
    status, events = await _events(g)
    assert (status, _text(events), events[-1]) == (200, "Hello", "[DONE]")
    last = events[-2]
    assert last["choices"] == []
    assert last["usage"]["total_tokens"] == 1100
    assert last["gateway"]["decision_id"] == g.events[0].decision_id
    assert all(e["model"] == "standard" for e in events[:-1])
    assert "fixture-small" not in json.dumps(events)
    assert g.provider.sent["stream_options"] == {"include_usage": True}
    e = g.events[0]
    assert (e.decision, e.stream, e.finish_reason, e.billed) == ("allow", True, "stop", "yes")
    assert e.cost_micro_usd == 140
    assert "Hel" not in e.to_json()
    assert lines.closed
    assert len(g.events) == 1


@pytest.mark.req("MGW-003")
async def test_the_openai_client_reads_the_stream_and_its_error(make: Make) -> None:
    g = make()
    client = AsyncOpenAI(
        base_url="http://mgw.test/v1",
        api_key=g.keys.token("demo-client", aud=AUDIENCE),
        http_client=g.http,
    )

    async def ask(key: str) -> list[Any]:
        stream = await client.chat.completions.create(
            model="standard",
            messages=[{"role": "user", "content": "hi"}],
            stream=True,
            extra_headers={"Idempotency-Key": key},
        )
        return [piece async for piece in stream]

    _answers(g, Lines([*TEXT, "[DONE]"]))
    pieces = await ask("stream-key-1")
    assert "".join(p.choices[0].delta.content or "" for p in pieces if p.choices) == "Hello"
    assert pieces[-1].usage.prompt_tokens == 1000
    _answers(g, Lines(TEXT[:3]))
    with pytest.raises(APIError):
        await ask("stream-key-2")
    assert len(g.provider.requests) == 2


async def _broken() -> None:
    raise httpx.ReadError(f"about {SECRET}")


@pytest.mark.req("MGW-021", "MGW-025")
@pytest.mark.parametrize("then", [None, _broken])
async def test_a_broken_stream_ends_once_and_is_never_repeated(make: Make, then: Any) -> None:
    g = make()
    _answers(g, Lines(TEXT[:3], then))
    status, events = await _events(g)
    assert status == 200
    assert events[-1]["error"]["code"] == "provider_unavailable"
    assert sum("error" in e for e in events) == 1
    assert SECRET not in json.dumps(events)
    assert len(g.provider.requests) == 1
    assert (g.events[0].decision, g.events[0].billed) == ("error", "unknown")
    assert len(g.events) == 1


@pytest.mark.req("MGW-014")
async def test_a_stream_of_another_model_sends_nothing(make: Make) -> None:
    g = make()
    _answers(g, Lines([_chunk({"content": "x"}, model="fixture-small-2"), "[DONE]"]))
    status, events = await _events(g)
    assert (status, events[0]["error"]["code"]) == (502, "provider_unavailable")
    status, events = await _events(g)
    assert (status, events[0]["error"]["reasons"]) == (422, ["suspended"])


@pytest.mark.req("MGW-003")
async def test_an_error_before_the_first_piece_is_a_plain_error(make: Make) -> None:
    g = make()
    g.provider.fail = lambda: httpx.Response(429, json={}, headers={"retry-after": "3"})
    status, events = await _events(g)
    assert (status, events[0]["error"]["code"]) == (429, "rate_limited")
    status, events = await _events(g, model="careful")
    assert (status, events[0]["error"]["field"]) == (400, "stream")


@pytest.mark.req("MGW-025")
@pytest.mark.parametrize("stream", [True, False])
async def test_a_caller_that_leaves_cancels_the_provider_call(make: Make, stream: bool) -> None:
    g = make()
    working, left = anyio.Event(), anyio.Event()

    async def hang() -> None:
        working.set()
        await anyio.sleep(30)

    lines = _answers(g, Lines(TEXT[:3], hang))
    body = json.dumps(
        {"model": "standard", "messages": [{"role": "user", "content": "x"}], "stream": stream}
    ).encode()
    inbox = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive() -> dict[str, Any]:
        if inbox:
            return inbox.pop()
        await left.wait()
        return {"type": "http.disconnect"}

    async def send(_: Any) -> None: ...

    headers = [(k.lower().encode(), v.encode()) for k, v in g.headers().items()]
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/chat/completions",
        "query_string": b"",
        "headers": headers,
    }
    with anyio.fail_after(10):
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(g.app, scope, receive, send)
            await working.wait()
            left.set()
    assert lines.closed
    e = g.events[0]
    assert (e.decision, e.reason, e.billed) == ("error", "caller_gone", "unknown")


# --- embeddings -----------------------------------------------------------------------------


def _embedding(items: Any) -> None:
    model = items["models"]["fixture-small"]
    drop = ("context_tokens", "max_output_tokens")
    items["models"]["fixture-embed"] = {k: v for k, v in model.items() if k not in drop} | {
        "id": "fixture-embed",
        "family": "fixture-embed",
        "kind": "embedding",
        "capabilities": [],
        "dimensions": 3,
    }
    items["prices"]["fixture-embed"] = items["prices"]["fixture-small"] | {
        "id": "fixture-embed",
        "model": "fixture-embed",
        "tiers": [{"above_input_tokens": 0, "input": 20000, "cached_input": 20000, "output": 0}],
    }
    items["deployments"]["fixture-embed"] = items["deployments"]["fixture-small"] | {
        "id": "fixture-embed",
        "model": "fixture-embed",
        "price": "fixture-embed",
        "provider_deployment": "embed-deployment",
    }
    standard = items["profiles"]["standard"]
    limits = {k: v for k, v in standard["limits"].items() if k != "max_output_tokens"}
    items["profiles"]["search"] = {k: v for k, v in standard.items() if k != "requires"} | {
        "id": "search",
        "kind": "embedding",
        "candidates": ["fixture-embed"],
        "vector_space": "fixture-embed-3",
        "limits": limits,
    }


async def _embed(g: Gateway, **fields: Any) -> tuple[int, dict[str, Any]]:
    body = {"model": "search", "input": [SECRET, "b"], **fields}
    resp = await g.http.post("/v1/embeddings", json=body, headers=g.headers())
    return resp.status_code, resp.json()


def _vectors(*vectors: Any) -> Callable[[], httpx.Response]:
    rows = [{"index": i, "embedding": v} for i, v in enumerate(vectors)]
    body = {
        "model": "fixture-embed",
        "data": rows[::-1],
        "usage": {"prompt_tokens": 500, "total_tokens": 500},
    }
    return lambda: httpx.Response(200, json=body)


@pytest.mark.req("MGW-003", "MGW-015")
async def test_embeddings_keep_their_order_and_name_their_space(make: Make) -> None:
    g = make(_embedding)
    g.provider.fail = _vectors([1.0, 2.0, 3.0], [4.0, 5.0, 6.0])
    status, body = await _embed(g)
    assert status == 200
    assert [d["embedding"][0] for d in body["data"]] == [1.0, 4.0]
    assert body["gateway"]["vector_space"] == "fixture-embed-3"
    assert body["usage"] == {"prompt_tokens": 500, "total_tokens": 500}
    assert g.provider.sent == {
        "model": "embed-deployment",
        "input": [SECRET, "b"],
        "encoding_format": "float",
    }
    e = g.events[0]
    assert (e.event, e.inputs, e.cost_micro_usd) == ("model.embed", 2, 10)
    assert SECRET not in e.to_json()


@pytest.mark.req("MGW-015")
async def test_the_openai_client_reads_base64_vectors(make: Make) -> None:
    g = make(_embedding)
    packed = base64.b64encode(struct.pack("<3f", 1.0, 2.0, 3.0)).decode()
    g.provider.fail = _vectors(packed)
    client = AsyncOpenAI(
        base_url="http://mgw.test/v1",
        api_key=g.keys.token("demo-client", aud=AUDIENCE),
        http_client=g.http,
    )
    made = await client.embeddings.create(
        model="search", input="a", extra_headers={"Idempotency-Key": "embed-key-1"}
    )
    assert made.data[0].embedding == [1.0, 2.0, 3.0]
    assert g.provider.sent["encoding_format"] == "base64"


@pytest.mark.req("MGW-015")
@pytest.mark.parametrize("vectors", [([1.0, 2.0], [1.0, 2.0]), ([1.0, 2.0, 3.0],)])
async def test_vectors_of_another_size_or_number_are_blocked(make: Make, vectors: Any) -> None:
    g = make(_embedding)
    g.provider.fail = _vectors(*vectors)
    status, body = await _embed(g)
    assert (status, body["error"]["code"]) == (502, "provider_unavailable")
    assert (await _embed(g))[0] == 422


@pytest.mark.req("MGW-015")
async def test_the_kinds_do_not_mix(make: Make) -> None:
    g = make(_embedding)
    assert (await g.chat(model="search"))[1]["error"]["code"] == "unknown_profile"
    assert (await _embed(g, model="standard"))[1]["error"]["code"] == "unknown_profile"
    status, body = await _embed(g, dimensions=256)
    assert (status, body["error"]["field"]) == (400, "dimensions")
    assert g.provider.requests == []


# --- the same contract for both providers ---------------------------------------------------


CONVERSE_USAGE = {
    "inputTokens": 600,
    "outputTokens": 100,
    "cacheReadInputTokens": 400,
    "totalTokens": 1100,
}
SCHEMA = {
    "type": "json_schema",
    "json_schema": {"name": "a", "strict": True, "schema": {"type": "object"}},
}


class Converse:
    """Stands in for Bedrock, in the shapes of its API reference."""

    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []
        self.fail: str | None = None
        self.stop = "end_turn"
        self.blocks: list[dict[str, Any]] = [{"text": "Hello"}]

    async def converse(self, model_id: str, body: dict[str, Any]) -> dict[str, Any]:
        self.bodies.append(body)
        if self.fail:
            raise BedrockFailure(self.fail)
        message = {"role": "assistant", "content": self.blocks}
        return {"output": {"message": message}, "stopReason": self.stop, "usage": CONVERSE_USAGE}

    async def converse_stream(
        self, model_id: str, body: dict[str, Any]
    ) -> AsyncIterator[dict[str, Any]]:
        self.bodies.append(body)
        yield {"messageStart": {"role": "assistant"}}
        for i, block in enumerate(self.blocks):
            if use := block.get("toolUse"):
                start = {"toolUse": {"toolUseId": use["toolUseId"], "name": use["name"]}}
                yield {"contentBlockStart": {"contentBlockIndex": i, "start": start}}
                text = json.dumps(use["input"])
                deltas: list[Any] = [{"toolUse": {"input": t}} for t in (text[:5], text[5:])]
            else:
                deltas = [{"text": t} for t in (block["text"][:3], block["text"][3:])]
            for delta in deltas:
                yield {"contentBlockDelta": {"contentBlockIndex": i, "delta": delta}}
            yield {"contentBlockStop": {"contentBlockIndex": i}}
        if self.fail:
            raise BedrockFailure(self.fail)
        yield {"messageStop": {"stopReason": self.stop}}
        yield {"metadata": {"usage": CONVERSE_USAGE, "metrics": {"latencyMs": 1}}}


def _bedrock(items: Any) -> None:
    items["deployments"]["fixture-bedrock"]["state"] = "approved"
    items["profiles"]["standard"]["candidates"] = ["fixture-bedrock"]


ARGUMENTS = {"id": "PAY-1042"}


def _provider(make: Make, name: str, *, tools: bool, stream: bool) -> Gateway:
    """Both stand-ins give the same answer, each in its own format."""
    if name == "bedrock":
        converse = Converse()
        if tools:
            use = {"toolUseId": CALL["id"], "name": "get_payment", "input": ARGUMENTS}
            converse.blocks, converse.stop = [{"toolUse": use}], "tool_use"
        return make(_bedrock, bedrock=converse)
    g = make()
    function = {"name": "get_payment", "arguments": json.dumps(ARGUMENTS)}
    call = {"id": CALL["id"], "type": "function", "function": function}
    if stream:
        first = {**call, "index": 0, "function": {"name": "get_payment", "arguments": ""}}
        parts = [
            {"index": 0, "function": {"arguments": t}}
            for t in (function["arguments"][:5], function["arguments"][5:])
        ]
        pieces = [
            _chunk({"role": "assistant", "tool_calls": [first]}),
            *[_chunk({"tool_calls": [p]}) for p in parts],
            _chunk({}, "tool_calls"),
            TEXT[-1],
        ]
        _answers(g, Lines([*(pieces if tools else TEXT), "[DONE]"]))
        return g
    message = {"role": "assistant", "content": None if tools else "Hello"}
    choice = {
        "finish_reason": "tool_calls" if tools else "stop",
        "message": message | ({"tool_calls": [call]} if tools else {}),
    }
    body = {"model": "fixture-small-1", "choices": [choice], "usage": USAGE}
    g.provider.fail = lambda: httpx.Response(200, json=body)
    return g


@pytest.mark.req("MGW-003")
@pytest.mark.parametrize("name", ["azure-openai", "bedrock"])
@pytest.mark.parametrize("tools", [False, True])
async def test_both_providers_give_the_same_answer(make: Make, name: str, tools: bool) -> None:
    g = _provider(make, name, tools=tools, stream=False)
    status, body = await g.chat(tools=[TOOL])
    assert status == 200, body
    choice = body["choices"][0]
    if tools:
        assert (choice["finish_reason"], choice["message"]["content"]) == ("tool_calls", None)
        (call,) = choice["message"]["tool_calls"]
        assert (call["id"], call["type"]) == (CALL["id"], "function")
        assert json.loads(call["function"]["arguments"]) == ARGUMENTS
    else:
        assert choice["message"] == {"role": "assistant", "content": "Hello"}
        assert choice["finish_reason"] == "stop"
    assert (body["usage"]["prompt_tokens"], body["usage"]["completion_tokens"]) == (1000, 100)


@pytest.mark.req("MGW-003")
@pytest.mark.parametrize("name", ["azure-openai", "bedrock"])
@pytest.mark.parametrize("tools", [False, True])
async def test_both_providers_stream_the_same_answer(make: Make, name: str, tools: bool) -> None:
    g = _provider(make, name, tools=tools, stream=True)
    status, events = await _events(g, tools=[TOOL])
    assert (status, events[-1]) == (200, "[DONE]")
    choices = [c for e in events[:-1] for c in e["choices"]]
    assert choices[-1]["finish_reason"] == ("tool_calls" if tools else "stop")
    if tools:
        calls = [t for c in choices for t in c["delta"].get("tool_calls", [])]
        assert (calls[0]["id"], calls[0]["function"]["name"]) == (CALL["id"], "get_payment")
        assert all(c["index"] == 0 for c in calls)
        text = "".join(c["function"]["arguments"] for c in calls)
        assert json.loads(text) == ARGUMENTS
    else:
        assert _text(events) == "Hello"
    assert events[-2]["usage"]["prompt_tokens"] == 1000


@pytest.mark.req("MGW-003")
def test_a_conversation_in_the_shape_of_converse() -> None:
    body = {
        "messages": [
            {"role": "system", "content": "Be brief."},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": None, "tool_calls": [CALL, {**CALL, "id": "call_2"}]},
            {"role": "tool", "tool_call_id": "call_abc-1", "content": "one"},
            {"role": "tool", "tool_call_id": "call_2", "content": ""},
        ],
        "tools": [TOOL],
        "tool_choice": {"type": "function", "function": {"name": "get_payment"}},
    }
    sent = to_converse(body, 50)
    use = {"name": "get_payment", "input": ARGUMENTS}
    assert sent["system"] == [{"text": "Be brief."}]
    assert sent["inferenceConfig"] == {"maxTokens": 50}
    assert [m["role"] for m in sent["messages"]] == ["user", "assistant", "user"]
    assert sent["messages"][1]["content"] == [
        {"toolUse": {"toolUseId": "call_abc-1", **use}},
        {"toolUse": {"toolUseId": "call_2", **use}},
    ]
    results = [b["toolResult"]["toolUseId"] for b in sent["messages"][2]["content"]]
    assert results == ["call_abc-1", "call_2"]
    (spec,) = sent["toolConfig"]["tools"]
    assert spec["toolSpec"]["inputSchema"] == {"json": TOOL["function"]["parameters"]}
    assert spec["toolSpec"]["strict"] is True
    assert sent["toolConfig"]["toolChoice"] == {"tool": {"name": "get_payment"}}


@pytest.mark.req("MGW-003", "MGW-020")
@pytest.mark.parametrize(
    "fields",
    [
        {"tools": [TOOL], "tool_choice": "none"},
        {"tools": [TOOL], "parallel_tool_calls": False},
        {"response_format": SCHEMA},
    ],
)
async def test_bedrock_never_drops_a_condition(make: Make, fields: dict[str, Any]) -> None:
    converse = Converse()
    g = make(_bedrock, bedrock=converse)
    status, body = await g.chat(**fields)
    assert (status, body["error"]["reasons"]) == (422, ["provider_cannot"])
    assert converse.bodies == []


@pytest.mark.req("MGW-025")
@pytest.mark.parametrize(
    ("name", "status", "billed"),
    [
        ("ThrottlingException", 429, "no"),
        ("ServiceUnavailableException", 502, "no"),
        ("ModelTimeoutException", 502, "unknown"),
        ("SomethingNewException", 502, "unknown"),
    ],
)
async def test_bedrock_failures(make: Make, name: str, status: int, billed: str) -> None:
    converse = Converse()
    converse.fail = name
    g = make(_bedrock, bedrock=converse)
    assert (await g.chat())[0] == status
    assert g.events[0].billed == billed


async def test_bedrock_makes_no_vectors_and_is_not_connected_by_default(make: Make) -> None:
    g = make(_bedrock)
    assert (await g.chat())[1]["error"]["reasons"] == ["not_connected"]
    with pytest.raises(ProviderError):
        await Bedrock(Converse()).embed(None, "", ["a"], "float")  # type: ignore[arg-type]
