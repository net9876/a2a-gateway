"""The policy file: how much of what a model may see (CTX-001, CTX-002)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

POLICIES = Path(__file__).parent / "policies"
SCHEMA = "context-policy/1"
_KEYS = {"schema", "name", "version", "window_tokens", "output_tokens", "sections", "fields"}


class PolicyError(ValueError):
    """There is no valid policy, so there is no model call."""


@dataclass(frozen=True, slots=True)
class ContextPolicy:
    name: str
    version: int
    window_tokens: int
    """For the whole request with its answer. Our own limit, far below the model's."""
    output_tokens: int
    sections: Mapping[str, int]
    """Most tokens per section. A section that is not named does not exist."""
    fields: Mapping[str, frozenset[str]]
    """Per source (a tool, or ``evidence``), the top-level fields a model may see."""

    @property
    def input_tokens(self) -> int:
        return self.window_tokens - self.output_tokens

    def select(self, source: str, data: Mapping[str, Any]) -> tuple[dict[str, Any], int]:
        """The listed fields with a plain value, and how many others were left out. An unknown
        source has none. A nested value is left out: its content is not named in the policy."""
        allowed = self.fields.get(source, frozenset[str]())
        kept = {
            k: v
            for k, v in data.items()
            if k in allowed and (v is None or isinstance(v, str | int | float))
        }
        return kept, len(data) - len(kept)


def _size(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise PolicyError(f"{what} must be a positive number")
    return value


def _object(value: object, what: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise PolicyError(f"{what} must be an object")
    return cast(dict[str, Any], value)


def parse_policy(raw: object) -> ContextPolicy:
    doc = _object(raw, "the policy")
    if set(doc) != _KEYS or doc["schema"] != SCHEMA:
        raise PolicyError(f"expected exactly the keys {sorted(_KEYS)} and schema {SCHEMA}")
    if not isinstance(doc["name"], str) or not doc["name"]:
        raise PolicyError("name is missing")
    fields: dict[str, frozenset[str]] = {}
    for source, names in _object(doc["fields"], "fields").items():
        if not isinstance(names, list) or not all(
            isinstance(n, str) and n for n in cast(list[object], names)
        ):
            raise PolicyError(f"fields.{source} must be a list of names")
        fields[source] = frozenset(cast(list[str], names))
    policy = ContextPolicy(
        name=doc["name"],
        version=_size(doc["version"], "version"),
        window_tokens=_size(doc["window_tokens"], "window_tokens"),
        output_tokens=_size(doc["output_tokens"], "output_tokens"),
        sections={
            k: _size(v, f"sections.{k}") for k, v in _object(doc["sections"], "sections").items()
        },
        fields=fields,
    )
    if policy.input_tokens <= 0:
        raise PolicyError("output_tokens leaves no room for input")
    return policy


def load_policy(name: str) -> ContextPolicy:
    try:
        raw: object = json.loads((POLICIES / f"{name}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise PolicyError(f"no readable policy {name}") from None
    policy = parse_policy(raw)
    if policy.name != name:
        raise PolicyError(f"the policy {name} has another name in it")
    return policy
