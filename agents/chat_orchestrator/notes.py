"""Which notes a user may keep, by ``notes-policy.json`` (CTX-005).

The word list is English and only helps the user; it is not the protection. That is elsewhere: a
note is data to the model, its numbers are not facts for a task, and the gateway checks a grant
against the user's own message.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from agent_context.compaction import codes

SENSITIVITIES = ("normal", "private")


@dataclass(frozen=True, slots=True)
class NotesPolicy:
    retention: timedelta
    max_notes: int
    max_chars: int
    to_model: frozenset[str]
    refuse_words: frozenset[str]

    def refusal(self, text: str, sensitivity: str) -> str | None:
        """An error code, or None when the note may be kept."""
        if sensitivity not in SENSITIVITIES or not text or len(text) > self.max_chars:
            return "invalid_note"
        if codes(text) or self.refuse_words & set(re.findall(r"\w+", text.lower())):
            return "note_not_allowed"
        return None


DEFAULT = Path(__file__).with_name("notes-policy.json")


def load(path: Path = DEFAULT) -> NotesPolicy:
    doc = json.loads(path.read_text(encoding="utf-8"))
    if doc.pop("schema") != "notes-policy/1":
        raise ValueError("unknown notes policy")
    policy = NotesPolicy(
        retention=timedelta(days=doc.pop("days")),
        max_notes=doc.pop("max_notes"),
        max_chars=doc.pop("max_chars"),
        to_model=frozenset(doc.pop("to_model")),
        refuse_words=frozenset(doc.pop("refuse_words")),
    )
    if doc or not policy.to_model <= set(SENSITIVITIES) or policy.retention <= timedelta(0):
        raise ValueError("invalid notes policy")
    return policy
