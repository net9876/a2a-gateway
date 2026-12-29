"""What ``GET /agents`` says this orchestrator may call.

The list is read again for every turn, so a changed catalog needs no redeploy. Names and
descriptions are data from other teams: they are shortened, given to the model as data, and
never used as an address. Only the alias is used, and only below the configured gateway URL.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, cast

ALIAS = re.compile(r"^[a-z0-9][a-z0-9-]{1,39}$")
MAX_AGENTS = 50
MAX_SKILLS = 20
MAX_TAGS = 10
MAX_TEXT = 400


@dataclass(frozen=True, slots=True)
class Skill:
    id: str
    name: str
    description: str
    tags: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class TaskType:
    """A task this user may start with the agent. The gateway authorizes it (ADR 0016)."""

    task: str
    description: str
    resource_type: str


@dataclass(frozen=True, slots=True)
class AgentOption:
    alias: str
    name: str
    description: str = ""
    skills: tuple[Skill, ...] = ()
    tasks: tuple[TaskType, ...] = ()
    """Not empty: the agent works only on one of these tasks, never on a plain message."""

    def for_model(self, skills: bool = True) -> dict[str, Any]:
        tasks = [
            {"task_type": t.task, "description": t.description, "resource": t.resource_type}
            for t in self.tasks
        ]
        return {
            **({"tasks": tasks} if tasks else {}),
            "alias": self.alias,
            "name": self.name,
            "description": self.description,
        } | (
            {
                "skills": [
                    {"name": s.name or s.id, "description": s.description, "tags": list(s.tags)}
                    for s in self.skills
                ]
            }
            if skills
            else {}
        )


class CatalogError(ValueError):
    """The gateway's answer is not an agent list."""


def _text(value: object) -> str:
    return " ".join(value.split())[:MAX_TEXT] if isinstance(value, str) else ""


def _dicts(value: object, limit: int) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    items = cast(list[object], value)[:limit]
    return [cast(dict[str, Any], i) for i in items if isinstance(i, dict)]


def _skill(doc: dict[str, Any]) -> Skill:
    tags = doc.get("tags")
    listed = cast(list[object], tags)[:MAX_TAGS] if isinstance(tags, list) else []
    return Skill(
        id=_text(doc.get("id")),
        name=_text(doc.get("name")),
        description=_text(doc.get("description")),
        tags=tuple(t for t in map(_text, listed) if t),
    )


def parse_catalog(doc: object) -> dict[str, AgentOption]:
    """``{alias: agent}`` in the gateway's order. ``description`` and ``skills`` may be missing
    (a gateway older than the enriched list): the model then sees the name only."""
    agents = cast(dict[str, Any], doc).get("agents") if isinstance(doc, dict) else None
    if not isinstance(agents, list):
        raise CatalogError("no agent list in the answer")
    out: dict[str, AgentOption] = {}
    for item in _dicts(cast(object, agents), MAX_AGENTS):
        alias = item.get("alias")
        if not isinstance(alias, str) or not ALIAS.match(alias):
            continue
        out[alias] = AgentOption(
            alias=alias,
            name=_text(item.get("name")) or alias,
            description=_text(item.get("description")),
            skills=tuple(_skill(s) for s in _dicts(item.get("skills"), MAX_SKILLS)),
            tasks=tuple(
                TaskType(
                    _text(t.get("task")), _text(t.get("description")), _text(t.get("resource_type"))
                )
                for t in _dicts(item.get("tasks"), MAX_SKILLS)
                if _text(t.get("task"))
            ),
        )
    return out
