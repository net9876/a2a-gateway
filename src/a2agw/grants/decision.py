"""Signed decisions of an enforcement point (GRT-002, RCP-001).

The gateway and the billing service both record what they decided as ``a2agw.decision/1``. An
ALLOW of the gateway travels to the agent as the *handoff*: it proves to the billing service
that the gateway saw this operation, on this delegation chain, for this approval.

A decision is not an outcome. ALLOW says a step may go ahead; only a receipt, backed by the
ledger, says what happened. Decisions hold references and amounts, never grants, tokens or
customer identifiers, so they may be shown to auditors.
"""

from __future__ import annotations

import time
import uuid
from typing import Any, Literal

from a2agw.grants.model import Approval, Denied, Effective, Operation
from a2agw.grants.signed import Record, RecordError, Signer, Trust

DECISION = "a2agw.decision/1"

AUTHORIZATION_KEY = "a2agw.authorization/v1"
"""A2A message metadata: ``{"operation": {...}, "grants": [...]}`` as a JSON string. A string,
because A2A metadata turns every number into a float, which would break the signatures."""
HANDOFF_KEY = "a2agw.handoff/v1"
"""A2A message metadata: the gateway's signed ALLOW. The gateway always overwrites it."""

Outcome = Literal["ALLOW", "DENY", "PENDING_REVIEW"]


def sign_decision(
    signer: Signer,
    *,
    enforcement_point: str,
    decision: Outcome,
    reason_code: str,
    trace_id: str | None,
    chain_root: str | None,
    caller: str | None,
    target: str,
    operation: Operation | None,
    approval: Approval | None,
    grant: Effective | None = None,
    exp: float | None = None,
    passed: list[str] | None = None,
    extra: dict[str, Any] | None = None,
) -> Record:
    """Values that were not verified or not supplied are left out, never guessed."""
    payload: dict[str, Any] = {
        "decision_id": f"dec_{uuid.uuid4().hex}",
        "enforcement_point": enforcement_point,
        "decision": decision,
        "reason_code": reason_code,
        "trace_id": trace_id,
        "chain_root": chain_root,
        "caller": caller,
        "target": target,
        "iat": int(time.time()),
        "exp": int(exp) if exp is not None else None,
        "checks_passed": list(passed or []),
    }
    if operation is not None:
        payload |= {
            "operation_id": operation.operation_id,
            "operation_digest": operation.digest,
            "payment_id": operation.payment_id,
            "requested_minor": operation.amount_minor,
            "currency": operation.currency,
        }
    if approval is not None:
        payload |= {
            "approval_id": approval.approval_id,
            "approval_ref": approval.ref,
            "approved_minor": approval.limit_minor,
            "approved_currency": approval.currency,
        }
    if grant is not None:
        payload |= {"grant_ref": grant.leaf.ref, "limit_minor": grant.leaf.limit_minor}
    payload |= extra or {}
    return signer.sign(DECISION, {k: v for k, v in payload.items() if v is not None})


def verify_handoff(
    record: Any,
    trust: Trust,
    *,
    operation: Operation,
    grant: Effective,
    presenter: str,
    now: float | None = None,
) -> dict[str, Any]:
    """The gateway's ALLOW for exactly this operation, grant and agent, on the chain the human
    approved. This is how a service that cannot read the gateway's HMAC chain checks it."""
    approval = grant.approval
    if record is None:
        raise Denied("handoff_missing", approval)
    try:
        _, p = trust.verify(record, type_=DECISION, role="gateway")
    except RecordError:
        raise Denied("handoff_invalid", approval) from None
    now = time.time() if now is None else now
    if p.get("decision") != "ALLOW" or not isinstance(p.get("exp"), int) or p["exp"] <= now:
        raise Denied("handoff_invalid", approval)
    if p.get("chain_root") != approval.chain_root:
        raise Denied("chain_root_mismatch", approval)
    if (
        p.get("operation_digest") != operation.digest
        or p.get("approval_ref") != approval.ref
        or p.get("grant_ref") != grant.leaf.ref
        or p.get("target") != presenter
    ):
        raise Denied("handoff_mismatch", approval)
    return p
