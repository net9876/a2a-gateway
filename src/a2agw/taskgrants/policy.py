"""Task Authorization Policy: ``registry/tasks/<task>.yaml`` (AUZ-004, ADR 0016).

One file per task type, reviewed in Git like every manifest. It says who may start the task,
which resource it is about, which business permissions it can ever carry, along which edges it
may be delegated, which tool and arguments each permission opens at which agent, and the
budgets all branches share. Whatever is not written here is denied.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Literal, cast

_NAME = r"^[a-z0-9][a-z0-9-]{1,39}$"
_PERMISSION = r"^[a-z][a-z0-9]*(\.[a-z][a-z0-9]*){1,4}$"
_TOOL = r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_.-]+$"
_NAMES: dict[str, Any] = {
    "type": "array",
    "minItems": 1,
    "uniqueItems": True,
    "items": {"type": "string", "pattern": _NAME},
}
_PERMISSIONS: dict[str, Any] = {
    "type": "array",
    "minItems": 1,
    "uniqueItems": True,
    "items": {"type": "string", "pattern": _PERMISSION},
}


def _count(maximum: int) -> dict[str, Any]:
    return {"type": "integer", "minimum": 1, "maximum": maximum}


TASK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "task",
        "version",
        "owner",
        "description",
        "initiators",
        "approval",
        "resource",
        "permissions",
        "paths",
        "tools",
        "budget",
    ],
    "properties": {
        "task": {"type": "string", "pattern": _NAME},
        "version": _count(1_000_000),
        "owner": {"type": "string", "minLength": 1},
        "description": {"type": "string", "minLength": 1},
        # Callers that may start this task for their signed-in user. Never an agent.
        "initiators": _NAMES,
        # required: refused until a verified approval exists; no such source is built yet.
        "approval": {"enum": ["none", "required"]},
        "resource": {
            "type": "object",
            "additionalProperties": False,
            "required": ["type", "pattern"],
            "properties": {
                "type": {"type": "string", "pattern": "^[a-z][a-z0-9-]{0,39}$"},
                "pattern": {"type": "string", "minLength": 1, "maxLength": 200},
            },
        },
        # Words in the user's request that ask for something else: clarify, do not guess.
        "conflicting_words": {
            "type": "array",
            "uniqueItems": True,
            "items": {"type": "string", "pattern": "^[a-z]{2,30}$"},
        },
        "permissions": {
            "type": "object",
            "minProperties": 1,
            "propertyNames": {"pattern": _PERMISSION},
            "additionalProperties": {
                "type": "object",
                "additionalProperties": False,
                "required": ["user_roles"],
                "properties": {
                    "user_roles": {
                        "type": "array",
                        "minItems": 1,
                        "items": {"type": "string", "minLength": 1},
                    }
                },
            },
        },
        "paths": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["from", "to", "permissions"],
                "properties": {
                    "from": {"type": "string", "pattern": _NAME},
                    "to": {"type": "string", "pattern": _NAME},
                    "permissions": _PERMISSIONS,
                },
            },
        },
        "tools": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["agent", "permission", "tool", "arguments", "max_calls"],
                "properties": {
                    "agent": {"type": "string", "pattern": _NAME},
                    "permission": {"type": "string", "pattern": _PERMISSION},
                    "tool": {"type": "string", "pattern": _TOOL},
                    # Every argument the call may have; one that is not named is refused.
                    "arguments": {
                        "type": "object",
                        "additionalProperties": {
                            "oneOf": [
                                {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": ["resource"],
                                    "properties": {"resource": {"const": True}},
                                },
                                {
                                    "type": "object",
                                    "additionalProperties": False,
                                    "required": ["one_of"],
                                    "properties": {
                                        "one_of": {
                                            "type": "array",
                                            "minItems": 1,
                                            "maxItems": 50,
                                            "items": {"type": ["string", "integer", "boolean"]},
                                        }
                                    },
                                },
                            ]
                        },
                    },
                    "max_calls": _count(100),
                },
            },
        },
        "budget": {
            "type": "object",
            "additionalProperties": False,
            "required": ["seconds", "depth", "fanout", "agent_calls", "tool_calls"],
            "properties": {
                # The MCP gateway accepts signed limits for at most 15 minutes.
                "seconds": _count(900),
                "depth": _count(10),
                "fanout": _count(20),
                "agent_calls": _count(1000),
                "tool_calls": _count(1000),
            },
        },
    },
}


class TaskPolicyError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Edge:
    source: str
    target: str
    permissions: frozenset[str]


@dataclass(frozen=True, slots=True)
class ToolRule:
    agent: str
    permission: str
    tool: str
    arguments: Mapping[str, Mapping[str, Any]]
    max_calls: int

    def limit(self, resource: str) -> dict[str, Any]:
        """As signed for the MCP gateway: the only values each argument may have."""
        return {
            "tool": self.tool,
            "arguments": {
                name: [resource] if "resource" in rule else list(rule["one_of"])
                for name, rule in sorted(self.arguments.items())
            },
            "max_calls": self.max_calls,
        }


@dataclass(frozen=True, slots=True)
class Budget:
    seconds: int
    depth: int
    fanout: int
    agent_calls: int
    tool_calls: int


@dataclass(frozen=True, slots=True)
class TaskPolicy:
    task: str
    version: int
    digest: str
    """SHA-256 of the reviewed document. A grant is bound to it: any change ends the grant."""
    description: str
    initiators: frozenset[str]
    approval: Literal["none", "required"]
    resource_type: str
    resource_pattern: str
    conflicting_words: frozenset[str]
    permissions: Mapping[str, frozenset[str]]
    """Permission to the user roles that open it."""
    edges: tuple[Edge, ...]
    tools: tuple[ToolRule, ...]
    budget: Budget

    def for_user(self, roles: Collection[str]) -> frozenset[str]:
        held = set(roles)
        return frozenset(p for p, need in self.permissions.items() if need & held)

    def edge(self, source: str, target: str) -> frozenset[str]:
        """Permissions ``source`` may hand to ``target``; empty: this path is not allowed."""
        return next(
            (e.permissions for e in self.edges if (e.source, e.target) == (source, target)),
            frozenset(),
        )

    def targets(self, source: str) -> list[str]:
        return sorted(e.target for e in self.edges if e.source == source)

    def tools_for(self, agent: str, permissions: Collection[str]) -> list[ToolRule]:
        return [t for t in self.tools if t.agent == agent and t.permission in permissions]

    def mentioned(self, text: str) -> list[str]:
        """The resources the user named, in order, each once. Not part of a longer word."""
        found = re.finditer(rf"(?<![\w-])(?:{self.resource_pattern})(?![\w-])", text)
        return list(dict.fromkeys(m.group(0) for m in found))

    def conflicts(self, text: str) -> bool:
        """Words of the request itself, not of the resource IDs in it."""
        said = re.sub(self.resource_pattern, " ", text).lower()
        return bool(self.conflicting_words & set(re.findall(r"[a-z]+", said)))


def parse_task(source: str, data: Mapping[str, Any], canonical: str) -> TaskPolicy:
    """``data`` already matches :data:`TASK_SCHEMA`; ``canonical`` is its canonical JSON."""
    try:
        re.compile(data["resource"]["pattern"])
    except re.error:
        raise TaskPolicyError(f"{source}: resource/pattern: not a regular expression") from None
    known = set(data["permissions"])
    edges = tuple(
        Edge(e["from"], e["to"], frozenset(e["permissions"]))
        for e in cast(list[dict[str, Any]], data["paths"])
    )
    tools = tuple(
        ToolRule(t["agent"], t["permission"], t["tool"], t["arguments"], t["max_calls"])
        for t in cast(list[dict[str, Any]], data["tools"])
    )
    used = {p for e in edges for p in e.permissions} | {t.permission for t in tools}
    if used - known:
        raise TaskPolicyError(f"{source}: unknown permissions {sorted(used - known)}")
    if len({(e.source, e.target) for e in edges}) != len(edges):
        raise TaskPolicyError(f"{source}: paths: the same edge is listed twice")
    if len({(t.agent, t.tool) for t in tools}) != len(tools):
        raise TaskPolicyError(f"{source}: tools: the same tool is listed twice for an agent")
    return TaskPolicy(
        task=data["task"],
        version=data["version"],
        digest=hashlib.sha256(canonical.encode()).hexdigest(),
        description=data["description"],
        initiators=frozenset(data["initiators"]),
        approval=data["approval"],
        resource_type=data["resource"]["type"],
        resource_pattern=data["resource"]["pattern"],
        conflicting_words=frozenset(data.get("conflicting_words", [])),
        permissions={p: frozenset(r["user_roles"]) for p, r in data["permissions"].items()},
        edges=edges,
        tools=tools,
        budget=Budget(**data["budget"]),
    )
