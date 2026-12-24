"""The shared event contract ``a2agw.trace-event/1`` and the evidence store (TRC-001).

Every component writes the same event shape. The fields are a closed list: there is no place
for a token, a grant, message text or a customer identifier, and unknown fields are refused.
``record`` holds a signed decision or receipt, which carries references and amounts only.

The gateway needs no change for this: :func:`from_audit` turns its audit events (AUD-001)
into trace events, so the demo passes :meth:`TraceStore.audit_sink` as the audit sink.
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from contextlib import closing
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from a2agw.audit.events import AuditEvent, canonical_json
from a2agw.grants.decision import DECISION

SCHEMA = "a2agw.trace-event/1"
TRACE_ID = re.compile(r"[0-9a-f]{32}")
RECEIPT = "a2agw.receipt/1"

# Component names, used by the events and the viewer.
GATEWAY = "a2a-gateway"
ISSUER = "approval-issuer"
REPORTING = "reporting-agent"
BILLING = "billing-agent"
SERVICE = "mock-billing"


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


@dataclass(frozen=True, slots=True)
class TraceEvent:
    trace_id: str
    component: str
    """Who observed this and wrote the event."""
    event: str
    """``call.allowed``, ``call.denied``, ``agent.reached``, ``approval.issued``,
    ``agent.claimed``, ``service.reached``, ``service.decision``, ``review.*``, ``receipt.issued``."""
    time: str = field(default_factory=now_iso)
    event_id: str = field(default_factory=lambda: f"evt_{uuid.uuid4().hex}")
    decision: str | None = None
    reason_code: str | None = None
    actor: str | None = None
    """Authenticated identity that caused the event (a caller, an approver, a reviewer)."""
    target: str | None = None
    chain_root: str | None = None
    approval_id: str | None = None
    grant_ref: str | None = None
    operation_id: str | None = None
    payment_id: str | None = None
    review_id: str | None = None
    receipt_id: str | None = None
    requested_minor: int | None = None
    limit_minor: int | None = None
    currency: str | None = None
    outcome: str | None = None
    evidence_ref: str | None = None
    note: str | None = None
    """A reviewer's reason. Written by a person, shown as text only."""
    record: dict[str, Any] | None = None
    schema: str = SCHEMA

    def __post_init__(self) -> None:
        if not TRACE_ID.fullmatch(self.trace_id):
            raise ValueError("trace_id must be 32 lower-case hex digits")
        if self.record is not None and self.record.get("type") not in (DECISION, RECEIPT):
            raise ValueError("only signed decisions and receipts may be stored in a trace")

    def to_doc(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v is not None}

    @classmethod
    def from_doc(cls, doc: dict[str, Any]) -> TraceEvent:
        unknown = set(doc) - {f.name for f in fields(cls)}
        if unknown or doc.get("schema") != SCHEMA:
            raise ValueError(f"not a {SCHEMA} event: {sorted(unknown)}")
        return cls(**doc)


def from_audit(e: AuditEvent) -> TraceEvent | None:
    """A gateway audit event as a trace event; None for events without a usable trace."""
    if e.trace_id is None or not TRACE_ID.fullmatch(e.trace_id):
        return None
    event = {"allow": "call.allowed", "deny": "call.denied"}.get(e.decision, "call.failed")
    decision = {"allow": "ALLOW", "deny": "DENY"}.get(e.decision)
    if e.signed_decision is not None:
        # The record states the authorization. A call that passed it can still fail later (the
        # agent returns an error, its response is withheld), and that is not a denial.
        refused = e.outcome == "authorization_denied"
        decision = "DENY" if refused else "ALLOW"
        if not refused and e.decision != "allow":
            event = "call.failed"
    return TraceEvent(
        trace_id=e.trace_id,
        component=GATEWAY,
        event=event,
        time=datetime.fromisoformat(e.time).isoformat(timespec="microseconds"),
        decision=decision,
        reason_code=e.reason or None,
        actor=e.caller or e.user_id,
        target=e.alias,
        chain_root=e.root_id,
        approval_id=e.approval_id,
        grant_ref=e.grant_ref,
        operation_id=e.operation_id,
        payment_id=e.payment_id,
        requested_minor=e.requested_minor,
        limit_minor=e.limit_minor,
        currency=e.currency,
        outcome=e.outcome,
        record=e.signed_decision,
    )


class TraceStore:
    """Append-only event store in SQLite. One short transaction per event."""

    def __init__(self, path: Path) -> None:
        self._path = path
        with closing(self._connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS trace_event ("
                "seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT UNIQUE NOT NULL, "
                "trace_id TEXT NOT NULL, time TEXT NOT NULL, line TEXT NOT NULL)"
            )
            db.execute("CREATE INDEX IF NOT EXISTS ix_trace ON trace_event (trace_id, time, seq)")

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._path, timeout=10)

    def add(self, event: TraceEvent) -> None:
        line = canonical_json(event.to_doc())
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO trace_event (event_id, trace_id, time, line) VALUES (?, ?, ?, ?)",
                (event.event_id, event.trace_id, event.time, line),
            )

    def audit_sink(self, event: AuditEvent) -> None:
        converted = from_audit(event)
        if converted is not None:
            self.add(converted)

    def read(self, trace_id: str) -> list[TraceEvent]:
        """The events of exactly one trace, in time order."""
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT line FROM trace_event WHERE trace_id = ? ORDER BY time, seq", (trace_id,)
            ).fetchall()
        return [TraceEvent.from_doc(json.loads(r[0])) for r in rows]
