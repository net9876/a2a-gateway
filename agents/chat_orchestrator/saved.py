"""What of a conversation is written to the database, and back (CTX-005).

Saved: the user's messages as written, what the chat itself said, IDs, status and references.
Not saved unless ``save_answers``: text and evidence from agents, and a summary, which may repeat
them. Never saved: the content of an authorized task, its grant, and any token.
"""

from __future__ import annotations

from typing import Any, cast

from agent_context import ContextPolicy, Summary, pinned

from chat_orchestrator.dialogue import Conversation, Failure, Message, OpenTask
from chat_orchestrator.planner import Memo

SCHEMA = "conversation-state/1"
NOT_SAVED = "[This answer was not saved. Ask again to get it.]"


def _task(task: OpenTask | None, save_answers: bool) -> dict[str, Any] | None:
    if task is None or task.grant:  # a grant is a secret and short-lived: the user asks again
        return None
    return {
        "alias": task.alias,
        "name": task.name,
        "task_id": task.task_id,
        "context_id": task.context_id,
        "question": task.question if save_answers else "",
    }


def dump(chat: Conversation, policy: ContextPolicy, *, save_answers: bool) -> dict[str, Any]:
    messages: list[dict[str, Any]] = []
    for m in chat.messages:
        own = m.agent is None and m.authorized is None
        full = own or (save_answers and m.authorized is None)
        messages.append(
            {
                "id": m.id,
                "role": m.role,
                "kind": m.kind,
                "text": m.text if full else None,
                "agent": m.agent,
                "evidence": list(m.evidence) if full else [],
                "task_id": m.task_id,
                "trace_id": m.trace_id,
                "authorized": m.authorized,
            }
        )
    users = [m for m in chat.messages if m.role == "user"]
    summary = chat.memo.summary if save_answers else None
    return {
        "schema": SCHEMA,
        # Message IDs, not copies: one place for each text.
        "goal": users[-1 - min(len(chat.asked_about), len(users) - 1)].id if users else None,
        "constraints": [m.id for m in users if pinned(policy, m.text)],
        "completed": [m.id for m in chat.messages if m.kind == "answer"],
        "waiting": _task(chat.waiting_for_user, save_answers),
        "unfinished": _task(chat.unfinished, save_answers),
        "messages": messages,
        "asked_about": list(chat.asked_about),
        "contexts": dict(chat.contexts),
        "summary": {"text": summary.text, "covers": summary.covers} if summary else None,
    }


def restore(id: str, version: int, state: dict[str, Any]) -> Conversation:
    """Raises ``ValueError`` for a document this version cannot read."""
    if state.get("schema") != SCHEMA:
        raise ValueError("unknown schema")

    def task(raw: Any) -> OpenTask | None:
        return OpenTask(**cast(dict[str, Any], raw)) if raw else None

    messages = [
        Message(
            role=m["role"],
            text=NOT_SAVED if m["text"] is None else m["text"],
            id=m["id"],
            kind=m["kind"],
            agent=m["agent"],
            evidence=tuple(m["evidence"]),
            task_id=m["task_id"],
            trace_id=m["trace_id"],
            authorized=m["authorized"],
        )
        for m in cast(list[dict[str, Any]], state["messages"])
    ]
    summary = state["summary"]
    failure = None
    if state["unfinished"]:
        failure = Failure("still_running", "check", "")
    elif messages and messages[-1].role == "user":
        failure = Failure("interrupted", "may_repeat", "")
    return Conversation(
        failure=failure,
        id=id,
        messages=messages,
        waiting_for_user=task(state["waiting"]),
        unfinished=task(state["unfinished"]),
        contexts=dict(state["contexts"]),
        asked_about=list(state["asked_about"]),
        memo=Memo(Summary(summary["text"], summary["covers"]) if summary else None),
        version=version,
    )
