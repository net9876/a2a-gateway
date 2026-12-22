"""Execution receipts and their independent verification (RCP-001).

A receipt is issued only by the billing service and only after it asked the ledger to act. A
request that was refused or held has a signed decision, and no receipt. Anyone with the public
keys can check a receipt; with read access to the ledger they can also check that it is true.

    uv run python -m refund_demo.receipts receipt.json --trust trust.json [--ledger-entry entry.json]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from a2agw.grants.model import APPROVAL, Operation
from a2agw.grants.signed import Record, RecordError, Trust, digest
from refund_demo.trace import RECEIPT

FIELDS = frozenset(
    {
        "receipt_id",
        "approval_id",
        "approval_ref",
        "grant_ref",
        "decision_id",
        "trace_id",
        "operation_id",
        "operation_digest",
        "payment_id",
        "payee_ref",
        "currency",
        "approved_minor",
        "limit_minor",
        "requested_minor",
        "outcome",
        "reason_code",
        "ledger_entry",
        "evidence_ref",
        "review_id",
        "supersedes",
        "issued_at",
    }
)
OUTCOMES = frozenset({"executed", "not_executed", "unknown"})


def payee_ref(customer_id: str) -> str:
    """A reference to the payee that does not show the customer identifier."""
    return "payee_" + hashlib.sha256(customer_id.encode()).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    ok: bool | None
    """None: could not be checked with what was supplied. Never counted as passed."""
    detail: str = ""


def verify_receipt(
    receipt: Any,
    trust: Trust,
    *,
    approval: Record | None = None,
    operation: Operation | None = None,
    ledger_entry: dict[str, Any] | None = None,
    ledger_checked: bool = False,
) -> list[Check]:
    """``ledger_checked`` says the ledger was asked; then no entry means "none exists"."""
    try:
        _, p = trust.verify(receipt, type_=RECEIPT, role="billing")
    except RecordError as e:
        return [Check("signature", False, e.code)]
    checks = [Check("signature", True, "signed by a trusted billing service")]
    checks.append(Check("format", set(p) <= FIELDS and p.get("outcome") in OUTCOMES))

    if approval is None:
        checks.append(Check("approval", None, "original approval not supplied"))
    else:
        try:
            _, a = trust.verify(approval, type_=APPROVAL, role="approval-issuer")
            bound = (
                p.get("approval_ref") == digest(approval)
                and p.get("approval_id") == a["approval_id"]
                and p.get("approved_minor") == a["limit_minor"]
                and p.get("payment_id") == a["payment_id"]
                and p.get("currency") == a["currency"]
                and p.get("payee_ref") == payee_ref(a["customer_id"])
                and p.get("requested_minor", 0) <= a["limit_minor"]
            )
            checks.append(Check("approval", bound, "" if bound else "does not match the receipt"))
        except RecordError as e:
            checks.append(Check("approval", False, e.code))

    if operation is None:
        checks.append(Check("operation", None, "operation not supplied"))
    else:
        checks.append(Check("operation", p.get("operation_digest") == operation.digest))

    claimed = p.get("ledger_entry")
    if not ledger_checked:
        checks.append(Check("outcome", None, "ledger not consulted"))
    elif p.get("outcome") == "executed":
        ok = (
            isinstance(claimed, dict)
            and claimed == ledger_entry
            and claimed.get("kind") == "refund"
            and claimed.get("amount_minor") == p.get("requested_minor")
            and claimed.get("operation_id") == p.get("operation_id")
            and claimed.get("approval_id") == p.get("approval_id")
        )
        checks.append(Check("outcome", ok, "" if ok else "the ledger does not confirm the refund"))
    elif p.get("outcome") == "not_executed":
        ok = ledger_entry is None or ledger_entry.get("kind") != "refund"
        checks.append(Check("outcome", ok, "" if ok else "the ledger does hold a refund"))
    else:
        checks.append(Check("outcome", None, "the outcome is unknown until it is reconciled"))
    return checks


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify an execution receipt.")
    parser.add_argument("receipt", type=Path)
    parser.add_argument("--trust", type=Path, required=True, help="public keys (trust.json)")
    parser.add_argument("--ledger-entry", type=Path, help="the ledger's own entry, as JSON")
    args = parser.parse_args()
    entry = json.loads(args.ledger_entry.read_text("utf-8")) if args.ledger_entry else None
    checks = verify_receipt(
        json.loads(args.receipt.read_text("utf-8")),
        Trust.from_file(args.trust),
        ledger_entry=entry,
        ledger_checked=entry is not None,
    )
    for c in checks:
        state = {True: "ok", False: "FAILED", None: "not checked"}[c.ok]
        print(f"{c.name:10} {state:12} {c.detail}")
    return 1 if any(c.ok is False for c in checks) else 0


if __name__ == "__main__":
    sys.exit(main())
