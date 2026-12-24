"""What one trace proves: the read model behind the Transaction Trace Viewer (TRC-001).

Rules, in this order:

- A statement needs evidence. Without it the value is ``unknown``, never a guess.
- Signed decisions and receipts are verified here again. A record that fails is not used.
- An agent counts as reached only if it, or something behind it, recorded the call. It counts
  as *not reached* only if a verified gateway denial explains why nothing was recorded.
- Money is answered by the ledger alone. A denial says nothing about money, and neither does
  an agent.
"""

from __future__ import annotations

from typing import Any

from a2agw.grants.decision import DECISION
from a2agw.grants.reasons import explain
from a2agw.grants.signed import RecordError, Trust
from refund_demo.ledger import MockLedger
from refund_demo.receipts import verify_receipt
from refund_demo.trace import (
    BILLING,
    GATEWAY,
    ISSUER,
    RECEIPT,
    REPORTING,
    SERVICE,
    TraceEvent,
    now_iso,
)

UNKNOWN = "unknown"
LABELS = {
    GATEWAY: "A2A Gateway",
    ISSUER: "Approval issuer",
    REPORTING: "Reporting agent",
    BILLING: "Billing agent",
    SERVICE: "Billing service (mock)",
    "ledger": "Payment ledger (mock)",
}


def label(name: str | None) -> str:
    return LABELS.get(name or "", name or UNKNOWN)


def _verify(event: TraceEvent, trust: Trust) -> bool | None:
    """True: signed by the component that wrote the event, for this trace. None: unsigned."""
    if event.record is None:
        return None
    role = "gateway" if event.component == GATEWAY else "billing"
    kind = RECEIPT if event.event == "receipt.issued" else DECISION
    try:
        _, p = trust.verify(event.record, type_=kind, role=role)
    except RecordError:
        return False
    if p.get("trace_id") != event.trace_id:
        return False
    if kind == DECISION:
        return (p["decision"], p["reason_code"]) == (event.decision, event.reason_code)
    return p["outcome"] == event.outcome


def _describe(e: TraceEvent) -> str:
    target = label(e.target)
    match e.event:
        case "call.allowed" if e.record is None:
            return f"Recorded that the call to {target} went through"
        case "call.allowed":
            return f"Checked the approval and let the refund request go to {target}"
        case "call.denied":
            return f"Stopped the refund request before it reached {target}"
        case "call.failed" if e.decision == "ALLOW":
            return f"Checked the approval and allowed the call to {target}, which did not complete"
        case "call.failed":
            return f"The call to {target} failed"
        case "agent.reached":
            return "Received the request"
        case "approval.issued":
            return f"Recorded the approval of {e.actor}"
        case "agent.requested":
            return f"Asked {target} for the refund"
        case "agent.claimed":
            return f'Agent reported "{e.outcome}" (a claim, not evidence)'
        case "service.reached":
            return "Received the refund request"
        case "service.decision":
            return {
                "ALLOW": "Verified everything again and allowed the refund",
                "DENY": "Refused the refund",
                "PENDING_REVIEW": "Put the refund on hold for a person",
            }.get(e.decision or "", "Decided")
        case "review.opened":
            return "Added to the review queue"
        case "review.approved":
            return f"{e.actor} approved after review"
        case "review.rejected":
            return f"{e.actor} rejected after review"
        case "review.evidence_refused":
            return f"{e.actor} supplied evidence that could not be verified"
        case "receipt.issued":
            return {
                "executed": "Issued a receipt: refund executed",
                "not_executed": "Issued a receipt: refund not executed",
            }.get(e.outcome or "", "Issued a receipt: outcome unknown")
        case _:
            return e.event


async def _money(
    ledger: MockLedger | None,
    operation_id: str | None,
    payment_id: str | None,
) -> dict[str, Any]:
    """Ask the ledger now. ``state``: refunded, none or unknown."""
    out: dict[str, Any] = {"state": UNKNOWN, "checked_at": now_iso(), "entry": None}
    if ledger is None or operation_id is None or payment_id is None:
        out["detail"] = "The ledger could not be asked: the trace does not name the request."
        return out
    try:
        entry = await ledger.entry(operation_id)
        payment = await ledger.payment(payment_id)
    except Exception:  # any failure means "not known", never "no money moved"
        out["detail"] = "The ledger could not be reached."
        return out
    if payment is not None:
        out |= {"payment_minor": payment.amount_minor, "refunded_minor": payment.refunded_minor}
    if entry is not None and entry.kind == "refund":
        out |= {
            "state": "refunded",
            "entry": entry.to_doc(),
            "amount_minor": entry.amount_minor,
            "currency": entry.currency,
            "detail": "The ledger holds a refund for this request.",
        }
    else:
        out |= {"state": "none", "detail": "The ledger holds no refund for this request."}
    return out


def _verdict(signed: list[TraceEvent], intended: bool) -> dict[str, Any]:
    if not signed:
        return {
            "status": "UNKNOWN",
            "by": None,
            "reason_code": None,
            "reason": "No verifiable decision was recorded for this request."
            if intended
            else "This trace holds no refund request.",
        }
    last = signed[-1]
    if last.component == GATEWAY and last.decision == "ALLOW":
        then = (
            f"the call to the {label(last.target).lower()} did not complete and"
            if last.event == "call.failed"
            else "but"
        )
        return {
            "status": "UNKNOWN",
            "by": None,
            "reason_code": None,
            "reason": f"The gateway let the request pass, {then} the billing service recorded no "
            "decision.",
        }
    status = {"ALLOW": "ALLOWED", "DENY": "DENIED", "PENDING_REVIEW": "ON HOLD"}
    return {
        "status": status[last.decision or ""],
        "by": last.component,
        "reason_code": last.reason_code,
        "reason": explain(last.reason_code or ""),
    }


async def build_view(
    trace_id: str, events: list[TraceEvent], trust: Trust, ledger: MockLedger | None
) -> dict[str, Any] | None:
    events = [e for e in events if e.trace_id == trace_id]
    if not events:
        return None
    checked = [(e, _verify(e, trust)) for e in events]
    signed = [e for e, ok in checked if ok and e.event != "receipt.issued"]
    receipts = [e for e, ok in checked if ok and e.event == "receipt.issued"]
    by: dict[str, list[TraceEvent]] = {}
    for e in events:
        by.setdefault(e.component, []).append(e)
    facts: dict[str, Any] = {}
    for e in signed:
        assert e.record is not None
        facts |= e.record["payload"]  # the latest verified decision wins
    warnings: list[str] = []

    first = next((e for e in by.get(GATEWAY, []) if e.target == REPORTING), None)
    requested = next((e for e in events if e.event == "agent.requested"), None)
    issued = [e for e in by.get(ISSUER, []) if e.event == "approval.issued"]
    approval_id = facts.get("approval_id")
    approval = next((e for e in issued if e.approval_id == approval_id), None)
    operation_id = facts.get("operation_id")
    money = await _money(ledger, operation_id, facts.get("payment_id"))

    # ---- who was reached -----------------------------------------------------------------
    gateway_billing = [e for e in signed if e.component == GATEWAY and e.target == BILLING]
    blocked = bool(gateway_billing) and all(e.decision == "DENY" for e in gateway_billing)
    service_seen = SERVICE in by
    behind = {BILLING: BILLING in by or service_seen, SERVICE: service_seen}
    limit = facts.get("limit_minor")

    def hop(name: str, reached: bool, limit_minor: int | None) -> dict[str, Any]:
        if reached:
            state, note = "reached", "Recorded the call"
        elif blocked and name != REPORTING:
            state, note = "not_reached", "The gateway stopped the call before this step"
        else:
            state, note = UNKNOWN, "No evidence either way"
        return {
            "name": name,
            "label": label(name),
            "state": state,
            "note": note,
            "limit_minor": limit_minor,
        }

    hops = [
        hop(GATEWAY, GATEWAY in by, None),
        hop(REPORTING, REPORTING in by, facts.get("approved_minor")),
        hop(BILLING, behind[BILLING], limit),
        hop(SERVICE, behind[SERVICE], limit if service_seen else None),
    ]
    # No entry proves that no refund is recorded. That the ledger was never asked needs a
    # verified decision that stopped the request.
    stopped = bool(signed) and signed[-1].decision != "ALLOW"
    ledger_state = UNKNOWN
    if money["state"] == "refunded":
        ledger_state = "reached"
    elif money["state"] == "none" and stopped:
        ledger_state = "not_reached"
    hops.append(
        {
            "name": "ledger",
            "label": label("ledger"),
            "state": ledger_state,
            "note": {
                "reached": "Holds an entry for this request",
                "not_reached": "Asked directly: no entry for this request",
            }.get(
                ledger_state,
                "Holds no entry for this request" if money["state"] == "none" else "Not asked",
            ),
            "limit_minor": None,
        }
    )
    if blocked and (behind[BILLING] or behind[SERVICE]):
        warnings.append("The gateway denied the request, yet a later step recorded a call.")

    # ---- contradictions ------------------------------------------------------------------
    claims = [e for e in events if e.event == "agent.claimed"]
    if any(c.outcome == "refunded" for c in claims) and money["state"] != "refunded":
        warnings.append("The billing agent reported a refund, but the ledger does not confirm it.")
    if any(ok is False for _, ok in checked):
        warnings.append("A signed record in this trace failed verification and was not used.")
    roots = {e.chain_root for e in events if e.chain_root}
    if len(roots) > 1:
        warnings.append(f"Events of {len(roots)} request chains share this trace ID.")

    receipt: dict[str, Any] | None = None
    if receipts:
        last = receipts[-1]
        assert last.record is not None
        checks = verify_receipt(
            last.record,
            trust,
            ledger_entry=money["entry"],
            ledger_checked=money["state"] != UNKNOWN
            and last.record["payload"]["operation_id"] == operation_id,
        )
        receipt = {
            "receipt_id": last.receipt_id,
            "outcome": last.outcome,
            "checks": [
                {"name": c.name, "ok": c.ok, "detail": c.detail}
                for c in checks
                if c.name in ("signature", "outcome")
            ],
        }
        if any(c.ok is False for c in checks):
            warnings.append("The receipt does not agree with the ledger.")

    return {
        "trace_id": trace_id,
        "verdict": _verdict(signed, requested is not None or bool(facts)),
        "initiator": {
            "name": first.actor if first and first.actor else UNKNOWN,
            "source": "signed in at the gateway" if first and first.actor else "no evidence",
        },
        "approver": {
            "name": approval.actor if approval and approval.actor else UNKNOWN,
            "source": "signed in at the approval issuer; approval verified"
            if approval
            else "no verified approval in this trace",
        },
        "approved_minor": facts.get("approved_minor"),
        "limit_minor": limit,
        "requested_minor": facts.get("requested_minor"),
        "currency": facts.get("approved_currency") or facts.get("currency"),
        "requested_currency": facts.get("currency"),
        "payment_id": facts.get("payment_id"),
        "money": money,
        "hops": hops,
        "receipt": receipt,
        "reviews": [
            {
                "time": e.time,
                "event": e.event,
                "review_id": e.review_id,
                "reviewer": e.actor,
                "note": e.note,
                "evidence_ref": e.evidence_ref,
                "reason_code": e.reason_code,
            }
            for e in events
            if e.event.startswith("review.")
        ],
        "warnings": warnings,
        "ids": {
            "approval_id": approval_id,
            "operation_id": operation_id,
            "chain_root": facts.get("chain_root"),
            "grant_ref": facts.get("grant_ref"),
            "decision_id": facts.get("decision_id"),
        },
        "timeline": [
            {
                "event_id": e.event_id,
                "time": e.time,
                "component": e.component,
                "label": label(e.component),
                "text": _describe(e),
                "decision": e.decision if e.record or e.decision == "DENY" else None,
                "reason_code": e.reason_code,
                "reason": explain(e.reason_code)
                if e.reason_code and e.reason_code != "authorized"
                else None,
                "requested_minor": e.requested_minor,
                "limit_minor": e.limit_minor,
                "currency": e.currency,
                "note": e.note,
                "checks_passed": e.record["payload"].get("checks_passed", [])
                if e.record and ok
                else [],
                "signature": {True: "verified", False: "INVALID", None: None}[ok],
            }
            for e, ok in checked
        ],
    }
