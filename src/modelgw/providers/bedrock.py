"""Amazon Bedrock, Converse and ConverseStream. Offline: nothing connects it to AWS yet.

It translates between our contract and Converse's documented shapes (API reference, read on
2026-12-30). The signed HTTP call is a ``Transport`` that somebody has to pass in; the service has
none, so a Bedrock deployment is never reachable.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any, Protocol, cast

from modelgw.providers.base import Answer, Failure, Piece, ProviderError, Usage, Vectors
from modelgw.registry.manifests import Deployment

_FINISH = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "tool_use": "tool_calls",
    "max_tokens": "length",
    "model_context_window_exceeded": "length",
    "guardrail_intervened": "content_filter",
    "content_filtered": "content_filter",
}  # malformed_model_output and malformed_tool_use are no usable answer
_NOT_RUN: dict[str, Failure] = {
    "ThrottlingException": "throttled",
    "ModelNotReadyException": "unavailable",
    "ServiceUnavailableException": "unavailable",
    "ValidationException": "refused",
    "AccessDeniedException": "refused",
    "ResourceNotFoundException": "refused",
}


class BedrockFailure(Exception):
    """The exception's name as Bedrock reports it, without its text."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.name = name


class Transport(Protocol):
    async def converse(self, model_id: str, body: dict[str, Any]) -> dict[str, Any]: ...

    def converse_stream(
        self, model_id: str, body: dict[str, Any]
    ) -> AsyncIterator[dict[str, Any]]: ...


def _texts(content: Any) -> list[dict[str, Any]]:
    given = cast(list[dict[str, Any]], content or [])
    parts: list[str] = [content] if isinstance(content, str) else [p["text"] for p in given]
    return [{"text": t} for t in parts if t]  # Converse refuses empty text


def _message(m: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    if m["role"] == "tool":
        result = {
            "toolUseId": m["tool_call_id"],
            "content": _texts(m["content"]) or [{"text": "(empty)"}],
        }
        return "user", [{"toolResult": result}]
    blocks = _texts(m.get("content"))
    for call in m.get("tool_calls", []):
        try:
            arguments = json.loads(call["function"]["arguments"])
        except ValueError:
            raise ProviderError("refused", billed="no") from None
        use = {"toolUseId": call["id"], "name": call["function"]["name"], "input": arguments}
        blocks.append({"toolUse": use})
    return m["role"], blocks


def to_converse(body: dict[str, Any], max_output_tokens: int) -> dict[str, Any]:
    system: list[dict[str, Any]] = []
    messages: list[dict[str, Any]] = []
    for m in body["messages"]:
        if m["role"] in ("system", "developer"):
            system += _texts(m["content"])
            continue
        role, blocks = _message(m)
        if messages and messages[-1]["role"] == role:  # turns must alternate
            messages[-1]["content"] += blocks
        elif blocks:
            messages.append({"role": role, "content": blocks})
    out: dict[str, Any] = {
        "messages": messages,
        "inferenceConfig": {"maxTokens": max_output_tokens},
    }
    if system:
        out["system"] = system
    if tools := body.get("tools"):
        specs: list[dict[str, Any]] = []
        for tool in tools:
            f = tool["function"]
            schema: dict[str, Any] = f.get("parameters") or {"type": "object", "properties": {}}
            spec: dict[str, Any] = {"name": f["name"], "inputSchema": {"json": schema}}
            if f.get("description"):
                spec["description"] = f["description"]
            if f.get("strict"):
                spec["strict"] = True
            specs.append({"toolSpec": spec})
        choice = body.get("tool_choice", "auto")
        if isinstance(choice, dict):
            chosen: dict[str, Any] = {"tool": {"name": body["tool_choice"]["function"]["name"]}}
        else:
            chosen = {"any": {}} if choice == "required" else {"auto": {}}
        out["toolConfig"] = {"tools": specs, "toolChoice": chosen}
    return out


def _usage(raw: dict[str, Any]) -> Usage:
    read, written = raw.get("cacheReadInputTokens", 0), raw.get("cacheWriteInputTokens", 0)
    return Usage(
        # inputTokens leaves out what was read from or written to the cache; ours is the sum.
        input_tokens=raw["inputTokens"] + read + written,
        output_tokens=raw["outputTokens"],
        cached_input_tokens=read,
        cache_write_tokens=written,
    )


def _finish(reason: str) -> str:
    if reason not in _FINISH:
        raise ProviderError("unavailable", billed="unknown")
    return _FINISH[reason]


def _failed(exc: BedrockFailure) -> ProviderError:
    kind = _NOT_RUN.get(exc.name)
    if kind is None:
        return ProviderError("unavailable", billed="unknown")
    return ProviderError(kind, billed="no")


class Bedrock:
    def __init__(self, transport: Transport) -> None:
        self._transport = transport

    def expects(self, deployment: Deployment) -> str:
        # Converse does not say which model answered. The ID in the request names the version.
        return deployment.provider_deployment

    def supports(self, body: dict[str, Any]) -> bool:
        """Converse has no way to say "no tool" or "one tool at a time", and structured text is
        not translated. Such a request goes elsewhere instead of losing its condition."""
        return (
            body.get("tool_choice") != "none"
            and body.get("parallel_tool_calls") is not False
            and body.get("response_format", {}).get("type", "text") == "text"
        )

    async def chat(
        self, deployment: Deployment, address: str, body: dict[str, Any], max_output_tokens: int
    ) -> Answer:
        sent = to_converse(body, max_output_tokens)
        try:
            data = await self._transport.converse(deployment.provider_deployment, sent)
        except BedrockFailure as exc:
            raise _failed(exc) from None
        try:
            finish = _finish(data["stopReason"])
            blocks = data["output"]["message"]["content"]
            message: dict[str, Any] = {
                "role": "assistant",
                "content": "".join(b["text"] for b in blocks if "text" in b) or None,
            }
            calls = [
                {
                    "id": b["toolUse"]["toolUseId"],
                    "type": "function",
                    "function": {
                        "name": b["toolUse"]["name"],
                        "arguments": json.dumps(b["toolUse"]["input"], ensure_ascii=False),
                    },
                }
                for b in blocks
                if "toolUse" in b
            ]
            if calls:
                message["tool_calls"] = calls
            choice = {"index": 0, "finish_reason": finish, "message": message}
            return Answer(deployment.provider_deployment, choice, _usage(data["usage"]))
        except (KeyError, TypeError) as exc:
            raise ProviderError("unavailable", billed="unknown") from exc

    async def stream(
        self, deployment: Deployment, address: str, body: dict[str, Any], max_output_tokens: int
    ) -> AsyncIterator[Piece]:
        sent = to_converse(body, max_output_tokens)
        tools: dict[int, int] = {}
        finished = False
        try:
            events = self._transport.converse_stream(deployment.provider_deployment, sent)
            async for event in events:
                if "messageStart" in event:
                    yield Piece(model=deployment.provider_deployment, delta={"role": "assistant"})
                elif "contentBlockStart" in event:
                    start = event["contentBlockStart"]
                    if use := start["start"].get("toolUse"):
                        n = tools[start["contentBlockIndex"]] = len(tools)
                        function = {"name": use["name"], "arguments": ""}
                        call = {"index": n, "id": use["toolUseId"], "type": "function"}
                        yield Piece(delta={"tool_calls": [{**call, "function": function}]})
                elif "contentBlockDelta" in event:
                    part = event["contentBlockDelta"]
                    if "text" in part["delta"]:
                        yield Piece(delta={"content": part["delta"]["text"]})
                    elif use := part["delta"].get("toolUse"):
                        n = tools[part["contentBlockIndex"]]
                        function = {"arguments": use["input"]}
                        yield Piece(delta={"tool_calls": [{"index": n, "function": function}]})
                elif "messageStop" in event:
                    finished = True
                    yield Piece(finish_reason=_finish(event["messageStop"]["stopReason"]))
                elif "metadata" in event:
                    yield Piece(usage=_usage(event["metadata"]["usage"]))
        except BedrockFailure as exc:
            raise _failed(exc) from None
        except (KeyError, TypeError) as exc:
            raise ProviderError("unavailable", billed="unknown") from exc
        if not finished:
            raise ProviderError("unavailable", billed="unknown")

    async def embed(
        self, deployment: Deployment, address: str, inputs: list[str], encoding: str
    ) -> Vectors:
        raise ProviderError("refused", billed="no")  # Converse makes no vectors
