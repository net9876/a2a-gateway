"""What the gateway itself can know about an answer: whether it has the form the request asked for.

A well-formed wrong answer passes. Whether an answer is right is the agent's to judge.
"""

from __future__ import annotations

import json
from typing import Any, cast

import jsonschema
from referencing import Registry


def problem(body: dict[str, Any], choice: dict[str, Any]) -> str | None:
    """A reason code, or None if nothing is wrong or it cannot be checked."""
    message = choice["message"]
    calls: list[dict[str, Any]] = message.get("tool_calls") or []
    wanted = body.get("tool_choice", "auto")
    if not calls:
        if wanted == "required" or isinstance(wanted, dict):
            return "tool_call_missing"
        return _text(body.get("response_format"), message.get("content"))
    if wanted == "none":
        return "tool_not_allowed"
    if len(calls) > 1 and body.get("parallel_tool_calls") is False:
        return "too_many_tool_calls"
    tools = {t["function"]["name"]: t["function"] for t in body.get("tools", [])}
    if isinstance(wanted, dict):
        name = cast(dict[str, Any], wanted)["function"]["name"]
        tools = {k: v for k, v in tools.items() if k == name}
    for call in calls:
        function = call["function"]
        if function["name"] not in tools:
            return "tool_not_allowed"
        schema = tools[function["name"]].get("parameters") or {"type": "object"}
        if not _fits(function["arguments"], schema):
            return "tool_arguments_invalid"
    return None


def _text(wanted: dict[str, Any] | None, content: str | None) -> str | None:
    if wanted is None or wanted["type"] != "json_schema":
        return None
    return None if _fits(content or "", wanted["json_schema"]["schema"]) else "text_invalid"


def _fits(text: str, schema: dict[str, Any]) -> bool:
    try:
        value: object = json.loads(text)
    except (ValueError, RecursionError):
        return False
    if _has_pattern(schema):
        return True  # a regular expression from a caller could keep this process busy for ever
    try:
        # An empty registry: a "$ref" to an address is never fetched.
        validator: Any = jsonschema.Draft202012Validator(schema, registry=Registry())
        return validator.is_valid(value)
    except Exception:  # the schema itself is broken; the provider took it, so not our finding
        return True


def _has_pattern(node: object) -> bool:
    if isinstance(node, dict):
        d = cast(dict[str, object], node)
        return "pattern" in d or "patternProperties" in d or any(map(_has_pattern, d.values()))
    return isinstance(node, list) and any(map(_has_pattern, cast(list[object], node)))
