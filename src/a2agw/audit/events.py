"""One audit event per call (AUD-001). JSON lines on the ``a2agw.audit`` logger in M1.

Events never carry tokens or message content (IDN-004): only identifiers, codes and timings.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from a2agw.dataplane.tracing import current_trace_id
from a2agw.identity.principal import Principal

Decision = Literal["allow", "deny", "error"]

audit_log = logging.getLogger("a2agw.audit")


@dataclass(slots=True)
class AuditEvent:
    event: str
    """``a2a.call``, ``auth.rejected``, ``access.denied``, ``registry.pin_mismatch``, ..."""
    decision: Decision
    reason: str = ""
    policy_id: str | None = None
    request_id: str = ""
    caller_kind: str | None = None
    caller: str | None = None
    client_id: str | None = None
    user_id: str | None = None
    tenant_id: str | None = None
    alias: str | None = None
    method: str | None = None
    binding: str | None = None
    """Protocol binding the caller used: ``JSONRPC`` or ``HTTP+JSON`` (PROTO-006)."""
    inbound_version: str | None = None
    outbound_version: str | None = None
    task_id: str | None = None
    context_id: str | None = None
    trace_id: str | None = field(default_factory=current_trace_id)
    """W3C trace ID of the request, when there is one (OBS-001)."""
    root_id: str | None = None
    """Delegation root this call belongs to (DLG-001)."""
    depth: int | None = None
    """Aliases on the delegation path, this call's target included."""

    # Calls under a task grant only (ADR 0016): what was decided, for which resource, and by
    # which node of the grant tree.
    task: str | None = None
    policy_version: int | None = None
    resource: str | None = None
    grant: str | None = None
    """The grant this event is about: presented, refused or issued."""
    parent_grant: str | None = None
    holder: str | None = None
    tool: str | None = None
    detail: dict[str, Any] | None = None

    # Protected calls only (GRT-002): references and amounts, never the grants themselves.
    approval_id: str | None = None
    grant_ref: str | None = None
    operation_id: str | None = None
    payment_id: str | None = None
    requested_minor: int | None = None
    limit_minor: int | None = None
    currency: str | None = None
    signed_decision: dict[str, Any] | None = None

    dlp: dict[str, Any] | None = None
    """``{"request"|"response": {action, count, rules, findings}}`` (SEC-005): rule names and
    places, never the matched values."""

    outcome: str | None = None
    duration_ms: float | None = None
    time: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def with_principal(self, principal: Principal | None) -> AuditEvent:
        if principal is not None:
            self.caller_kind = principal.kind
            self.caller = principal.caller
            self.client_id = principal.client_id
            self.user_id = principal.user_id
            self.tenant_id = principal.tenant_id if principal.user_id else None
        return self

    def to_json(self) -> str:
        return canonical_json({k: v for k, v in asdict(self).items() if v is not None})


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


AuditSink = Callable[[AuditEvent], None]


def log_sink(event: AuditEvent) -> None:
    audit_log.info(event.to_json())


class MemorySink:
    """Collects events; used by tests."""

    def __init__(self) -> None:
        self.events: list[AuditEvent] = []

    def __call__(self, event: AuditEvent) -> None:
        self.events.append(event)
