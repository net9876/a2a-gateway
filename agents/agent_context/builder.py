"""The Context Builder: whole items in, by need and age, until the policy's limits.

An item goes in whole, in its short form, or not at all (CTX-003). The order of the request is the
order of the items; only the choice depends on size. The same input gives the same request.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from agent_context.policy import ContextPolicy, PolicyError

Message = dict[str, Any]
PER_MESSAGE = 8
"""For the role and separators a provider adds to every message."""


class ContextOverflow(Exception):
    """Something mandatory does not fit. Names the section, never the content."""

    def __init__(self, section: str) -> None:
        super().__init__(f"context_overflow: {section}")
        self.section = section


@dataclass(frozen=True, slots=True)
class Item:
    section: str
    messages: tuple[Message, ...] = field(repr=False)
    """One message, or several that only make sense together: a tool call and its results."""
    required: bool = False
    rank: int = 0
    """Among optional items the higher rank is chosen first, then the later item."""
    short: tuple[Message, ...] | None = field(default=None, repr=False)
    """Written by code from facts, for when the whole item does not fit. A mandatory item with
    neither form fitting is an overflow."""


@dataclass(frozen=True, slots=True)
class Report:
    """Sizes and counts only: safe for logs, spans and metrics (CTX-007)."""

    policy: str
    tokens: Mapping[str, int]
    """Estimate per section, ``tools`` included."""
    limit: int
    shortened: int
    omitted: int
    reduced: frozenset[str] = frozenset()
    """Sections where an item was shortened or left out."""

    @property
    def total(self) -> int:
        return sum(self.tokens.values())


@dataclass(frozen=True, slots=True)
class Built:
    messages: list[Message] = field(repr=False)
    report: Report


def estimate_tokens(value: object) -> int:
    """Two bytes of UTF-8 per token. Real text needs fewer tokens, so this errs on the careful
    side; it is not a proven upper bound (one token per byte would be)."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return (len(text.encode("utf-8", "replace")) + 1) // 2


def _size(messages: Sequence[Message]) -> int:
    return sum(PER_MESSAGE + estimate_tokens(m) for m in messages)


def _omitted_note(count: int) -> Message:
    return {
        "role": "system",
        "content": f"{count} earlier messages are not shown because of their size. If the request "
        "depends on them, ask the user.",
    }


_NOTE_TOKENS = _size([_omitted_note(1_000_000)])


def build(policy: ContextPolicy, items: Sequence[Item], tools: Sequence[Any] = ()) -> Built:
    used: dict[str, int] = {}

    def fits(section: str, size: int, reserve: int) -> bool:
        if section not in policy.sections:
            raise PolicyError(f"the policy {policy.name} has no section {section}")
        in_section = used.get(section, 0) + size
        in_total = sum(used.values()) + size + reserve
        return in_section <= policy.sections[section] and in_total <= policy.input_tokens

    if tools:
        size = estimate_tokens(list(tools))
        if not fits("tools", size, 0):
            raise ContextOverflow("tools")
        used["tools"] = size

    chosen: dict[int, tuple[Message, ...]] = {}
    shortened = 0

    def take(i: int, reserve: int) -> bool:
        nonlocal shortened
        item = items[i]
        for form in (item.messages, item.short):
            if form is None:
                continue
            size = _size(form)
            if fits(item.section, size, reserve):
                used[item.section] = used.get(item.section, 0) + size
                chosen[i] = form
                shortened += form is not item.messages
                return True
        return False

    for i, item in enumerate(items):
        if item.required and not take(i, 0):
            raise ContextOverflow(item.section)
    optional = [i for i, item in enumerate(items) if not item.required]
    optional.sort(key=lambda i: (items[i].rank, i), reverse=True)
    dropped = [i for i in optional if not take(i, _NOTE_TOKENS)]  # room for the note stays free

    messages: list[Message] = []
    noted = False
    for i in range(len(items)):
        if i in chosen:
            messages += chosen[i]
        elif not noted:
            messages.append(_omitted_note(len(dropped)))
            used["note"] = _size(messages[-1:])
            noted = True
    report = Report(
        policy=f"{policy.name}@{policy.version}",
        tokens=used,
        limit=policy.input_tokens,
        shortened=shortened,
        omitted=len(dropped),
        reduced=frozenset(
            item.section for i, item in enumerate(items) if chosen.get(i) is not item.messages
        ),
    )
    # The note was only reserved for when optional items were looked at; required ones may have
    # used the rest.
    if report.total > policy.input_tokens:
        raise ContextOverflow("note")
    return Built(messages, report)
