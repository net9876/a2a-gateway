"""Contract version 1 (MGW-003): a strict subset of OpenAI Chat Completions.

What is not listed is refused, not passed on. Tool definitions, calls, IDs and results are not
interpreted, only forwarded.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, cast

import jsonschema

from modelgw.errors import GatewayError
from modelgw.registry.manifests import DATA_CLASSES, DataClass

_TEXT = {"type": "string"}
_NAME = {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,64}$"}


def _object(required: dict[str, Any], optional: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(required),
        "properties": {**required, **(optional or {})},
    }


_PARTS = {
    "type": "array",
    "minItems": 1,
    "items": _object({"type": {"const": "text"}, "text": _TEXT}),
}
_CONTENT = {"anyOf": [_TEXT, _PARTS]}
_TOOL_CALL = _object(
    {
        "id": {"type": "string", "minLength": 1, "maxLength": 256},
        "type": {"const": "function"},
        "function": _object({"name": _NAME, "arguments": _TEXT}),
    }
)
_MESSAGES: dict[str, dict[str, Any]] = {
    **{
        role: _object({"role": {"const": role}, "content": _CONTENT})
        for role in ("system", "developer", "user")
    },
    "assistant": _object(
        {"role": {"const": "assistant"}},
        {
            "content": {"anyOf": [_TEXT, _PARTS, {"type": "null"}]},
            "refusal": {"type": ["string", "null"]},
            "tool_calls": {"type": "array", "minItems": 1, "maxItems": 128, "items": _TOOL_CALL},
        },
    ),
    "tool": _object(
        {
            "role": {"const": "tool"},
            "tool_call_id": {"type": "string", "minLength": 1, "maxLength": 256},
            "content": _CONTENT,
        }
    ),
}
_FUNCTION = _object(
    {"name": _NAME},
    {
        "description": _TEXT,
        "parameters": {"type": "object"},
        "strict": {"type": ["boolean", "null"]},
    },
)
CHAT = _object(
    {
        "model": {"type": "string", "minLength": 1, "maxLength": 64},
        "messages": {"type": "array", "minItems": 1, "maxItems": 2000, "items": {"type": "object"}},
    },
    {
        "tools": {
            "type": "array",
            "minItems": 1,
            "maxItems": 128,
            "items": _object({"type": {"const": "function"}, "function": _FUNCTION}),
        },
        "tool_choice": {
            "anyOf": [
                {"enum": ["none", "auto", "required"]},
                _object({"type": {"const": "function"}, "function": _object({"name": _NAME})}),
            ]
        },
        "parallel_tool_calls": {"type": "boolean"},
        "response_format": {
            "anyOf": [
                _object({"type": {"const": "text"}}),
                _object(
                    {
                        "type": {"const": "json_schema"},
                        "json_schema": _object(
                            {"name": _NAME, "schema": {"type": "object"}},
                            {"description": _TEXT, "strict": {"type": ["boolean", "null"]}},
                        ),
                    }
                ),
            ]
        },
        "max_completion_tokens": {"type": "integer", "minimum": 1},
        "stream": {"type": "boolean"},
        "gateway": _object(
            {},
            {
                "version": {"const": 1},
                "purpose": {"type": "string", "maxLength": 40},
                "data_class": {"enum": list(DATA_CLASSES)},
                "deadline_ms": {"type": "integer", "minimum": 1},
                "correlation_id": {"type": "string", "pattern": "^[A-Za-z0-9._:-]{1,128}$"},
                # The decision whose answer was not good enough.
                "escalate_from": {"type": "string", "pattern": "^mgw-[0-9a-f]{32}$"},
            },
        ),
    },
)
EMBEDDINGS = _object(
    {
        "model": CHAT["properties"]["model"],
        "input": {
            "anyOf": [
                {"type": "string", "minLength": 1},
                {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 2048,
                    "items": {"type": "string", "minLength": 1},
                },
            ]
        },
    },
    {
        "encoding_format": {"enum": ["float", "base64"]},
        "gateway": CHAT["properties"]["gateway"],
    },
)
_EMBEDDINGS = jsonschema.Draft202012Validator(EMBEDDINGS)
_CHAT = jsonschema.Draft202012Validator(CHAT)
_MESSAGE = {role: jsonschema.Draft202012Validator(s) for role, s in _MESSAGES.items()}
_FORWARDED = ("messages", "tools", "tool_choice", "parallel_tool_calls", "response_format")


@dataclass(frozen=True, slots=True)
class Options:
    """The parts both kinds of request share."""

    profile: str
    purpose: str | None
    data_class: DataClass | None
    deadline_ms: int | None
    correlation_id: str | None


@dataclass(frozen=True, slots=True)
class ChatRequest:
    options: Options
    forward: dict[str, Any]
    """What the provider gets, unchanged."""
    max_output_tokens: int | None
    needs: frozenset[str]
    """Capabilities this request uses."""
    stream: bool
    escalate_from: str | None


@dataclass(frozen=True, slots=True)
class EmbeddingRequest:
    options: Options
    inputs: list[str]
    encoding: str


def _options(body: dict[str, Any]) -> Options:
    ext = body.get("gateway", {})
    return Options(
        profile=body["model"],
        purpose=ext.get("purpose"),
        data_class=ext.get("data_class"),
        deadline_ms=ext.get("deadline_ms"),
        correlation_id=ext.get("correlation_id"),
    )


def _refuse(validator: Any, value: object, where: str = "") -> None:
    error = next(iter(validator.iter_errors(value)), None)
    if error is None:
        return
    # The library's own text quotes the value, which is content. Only the place is named.
    path = "/".join([where] * bool(where) + [str(p) for p in error.absolute_path])
    if error.validator == "additionalProperties":
        known = cast(Mapping[str, Any], error.schema["properties"])
        extra = sorted(str(k)[:64] for k in error.instance if k not in known)
        field = "/".join([path] * bool(path) + extra[:1])
        raise GatewayError("unsupported_field", "This field is not supported.", field=field)
    raise GatewayError(
        "invalid_request",
        "This field is missing, or its value is not allowed.",
        field=path or "(body)",
        rule=str(error.validator),
    )


def parse_json(raw: bytes) -> dict[str, Any]:
    try:
        body: object = json.loads(raw)
    except (ValueError, RecursionError):
        raise GatewayError("invalid_request", "The body is not valid JSON.") from None
    if not isinstance(body, dict):
        raise GatewayError("invalid_request", "The body must be a JSON object.")
    return cast(dict[str, Any], body)


def parse_chat(body: dict[str, Any]) -> ChatRequest:
    _refuse(_CHAT, body)
    for i, message in enumerate(body["messages"]):
        role = message.get("role")
        if not isinstance(role, str) or role not in _MESSAGE:
            raise GatewayError("invalid_request", "Unknown role.", field=f"messages/{i}/role")
        _refuse(_MESSAGE[role], message, f"messages/{i}")
    tools = body.get("tools", [])
    if not tools and ("tool_choice" in body or "parallel_tool_calls" in body):
        raise GatewayError("invalid_request", "tool_choice needs tools.", field="tools")
    needs: set[str] = set()
    if tools:
        needs.add("tools")
        if body.get("parallel_tool_calls"):
            needs.add("parallel_tools")
        if any(t["function"].get("strict") for t in tools):
            needs.add("structured_output")
    if body.get("response_format", {}).get("type") == "json_schema":
        needs.add("structured_output")
    if body.get("stream"):
        needs.add("streaming")
    return ChatRequest(
        options=_options(body),
        forward={k: body[k] for k in _FORWARDED if k in body},
        max_output_tokens=body.get("max_completion_tokens"),
        needs=frozenset(needs),
        stream=bool(body.get("stream")),
        escalate_from=body.get("gateway", {}).get("escalate_from"),
    )


def parse_embeddings(body: dict[str, Any]) -> EmbeddingRequest:
    _refuse(_EMBEDDINGS, body)
    given = body["input"]
    return EmbeddingRequest(
        options=_options(body),
        inputs=[given] if isinstance(given, str) else given,
        encoding=body.get("encoding_format", "float"),
    )
