"""Signed approvals and grants, without the network: linkage, narrowing, forgery (GRT-001)."""

from __future__ import annotations

import copy
import json
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest

from a2agw.grants.model import (
    GRANT,
    Denied,
    LocalPolicy,
    Operation,
    authorize,
    issue_approval,
    narrow,
    verify_grants,
)
from a2agw.grants.reasons import REASONS
from a2agw.grants.signed import Record, RecordError, Signer, Trust, digest, strict_loads

pytestmark = pytest.mark.req("GRT-001")

ISSUER = Signer.generate("issuer")
REPORTING = Signer.generate("reporting")
BILLING = Signer.generate("billing")
TRUST = (
    Trust()
    .add_signer("approval-issuer", ISSUER)
    .add_signer("agent", REPORTING)
    .add_signer("agent", BILLING)
)
OP = Operation("op_1", "refund.create", "PAY-1", "CUST-1", 10_000, "USD", "damaged_item")
POLICY = LocalPolicy("refund.create", "billing-service", 50_000, frozenset({"USD"}))


def approval(signer: Signer = ISSUER, **changes: Any) -> Record:
    values: dict[str, Any] = {
        "approver": "alex",
        "limit_minor": 10_000,
        "audience": "billing-service",
        "delegate": "reporting",
        "chain_root": "root-1",
        "ttl_seconds": 600,
    }
    return issue_approval(signer, OP, **(values | changes))


def child(parent: Record, signer: Signer = REPORTING, **changes: Any) -> Record:
    """A child grant signed as given, without the limits :func:`narrow` applies."""
    p = parent["payload"]
    values = {
        "parent": digest(parent),
        "approval_id": p["approval_id"],
        "delegate": "billing",
        "limit_minor": p["limit_minor"],
        "redelegations_left": 0,
        "iat": int(time.time()),
        "exp": p["exp"],
    }
    return signer.sign(GRANT, values | changes)


def refused(records: Any, code: str, *, now: float | None = None) -> Denied:
    with pytest.raises(Denied) as e:
        verify_grants(records, TRUST, now=now)
    assert e.value.code == code
    assert code in REASONS
    return e.value


def test_a_narrowed_grant_is_the_effective_right() -> None:
    grants = narrow(REPORTING, [approval()], delegate="billing", limit_minor=6_000, ttl_seconds=60)
    grant = verify_grants(grants, TRUST)
    assert (grant.approval.limit_minor, grant.leaf.limit_minor) == (10_000, 6_000)
    assert grant.leaf.exp < grant.approval.exp
    assert grant.delegates == ("reporting", "billing")
    authorize(replace(OP, amount_minor=6_000), grant, POLICY)
    with pytest.raises(Denied, match="amount_exceeds_grant"):
        authorize(replace(OP, amount_minor=6_001), grant, POLICY)


def test_narrow_never_widens() -> None:
    root = approval()
    wide = narrow(REPORTING, [root], delegate="billing", limit_minor=99_999, ttl_seconds=99_999)
    leaf = verify_grants(wide, TRUST).leaf
    assert (leaf.limit_minor, leaf.exp) == (10_000, root["payload"]["exp"])


@pytest.mark.parametrize(
    "changes",
    [
        {"limit_minor": 10_001},
        {"exp": int(time.time()) + 99_999},
        {"redelegations_left": 1},
    ],
)
def test_a_wider_child_is_refused(changes: dict[str, Any]) -> None:
    root = approval()
    refused([root, child(root, **changes)], "grant_widened")


@pytest.mark.parametrize("name", ["payment_id", "currency", "action", "chain_root", "audience"])
def test_a_child_cannot_restate_the_scope(name: str) -> None:
    root = approval()
    changes: dict[str, Any] = {name: "other"}
    refused([root, child(root, **changes)], "grant_scope_change")


def test_missing_and_malformed_grants() -> None:
    refused(None, "authorization_missing")
    refused([], "authorization_missing")
    refused("text", "authorization_malformed")
    refused([{"type": "x"}], "authorization_malformed")
    refused([child(approval())], "authorization_malformed")  # a child alone is no approval
    refused([approval()] * 9, "authorization_malformed")


def _tampered(record: Record, **changes: Any) -> Record:
    out = copy.deepcopy(record)
    out["payload"].update(changes)
    return out


def test_forged_approvals() -> None:
    refused([_tampered(approval(), limit_minor=100_000)], "approval_forged")
    refused([approval(Signer.generate("issuer"))], "approval_untrusted")  # same name, other key
    # An agent is trusted to delegate, not to approve.
    e = refused([approval(REPORTING)], "approval_untrusted")
    assert e.approval is None  # a forged approval is never reported as an approval


def test_forged_and_unlinked_children() -> None:
    root, other = approval(), approval()
    refused([root, _tampered(child(root), delegate="mallory")], "grant_forged")
    refused([root, child(root, Signer.generate("reporting"))], "grant_forged")
    refused([root, child(other)], "grant_unlinked")
    refused([root, child(root, approval_id="apr_other")], "grant_unlinked")
    # Signed by a trusted agent that does not hold the parent.
    refused([root, child(root, BILLING)], "holder_mismatch")


def test_redelegation_needs_permission() -> None:
    root = approval(max_redelegations=0)
    refused([root, child(root)], "redelegation_not_allowed")
    root = approval(max_redelegations=1)
    first = child(root)
    refused([root, first, child(first, BILLING, delegate="third")], "redelegation_not_allowed")


def test_expiry() -> None:
    root = approval()
    short = narrow(REPORTING, [root], delegate="billing", ttl_seconds=10)
    refused(short, "grant_expired", now=time.time() + 20)
    refused(short, "approval_expired", now=time.time() + 601)
    refused([approval(now=time.time() + 300)], "approval_not_yet_valid")


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"action": "refund.other"}, "action_mismatch"),
        ({"payment_id": "PAY-2"}, "payment_mismatch"),
        ({"customer_id": "CUST-2"}, "customer_mismatch"),
        ({"currency": "EUR"}, "currency_mismatch"),
        ({"reason": "goodwill"}, "reason_mismatch"),
        ({"amount_minor": 100_000}, "amount_exceeds_grant"),
    ],
)
def test_an_operation_outside_the_approval(change: dict[str, Any], code: str) -> None:
    grant = verify_grants([approval()], TRUST)
    with pytest.raises(Denied) as e:
        authorize(replace(OP, **change), grant, POLICY)
    assert e.value.code == code


def test_local_policy_still_applies() -> None:
    grant = verify_grants([approval(limit_minor=90_000)], TRUST)
    for policy, code in (
        (replace(POLICY, max_amount_minor=9_999), "amount_exceeds_policy"),
        (replace(POLICY, currencies=frozenset({"EUR"})), "currency_not_allowed"),
        (replace(POLICY, audience="other"), "audience_mismatch"),
    ):
        with pytest.raises(Denied, match=code):
            authorize(OP, grant, policy)


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.pop("payment_id"),
        lambda d: d.update(extra="x"),
        lambda d: d.update(amount_minor=0),
        lambda d: d.update(amount_minor=-5),
        lambda d: d.update(amount_minor=100.0),
        lambda d: d.update(amount_minor=True),
        lambda d: d.update(amount_minor="100"),
        lambda d: d.update(currency="usd"),
        lambda d: d.update(payment_id="PAY-1\n"),
    ],
)
def test_malformed_operations(change: Callable[[dict[str, Any]], Any]) -> None:
    doc = OP.to_doc()
    change(doc)
    with pytest.raises(Denied, match="operation_malformed"):
        Operation.parse(doc)


def test_records_of_one_type_do_not_pass_as_another() -> None:
    record = approval()
    with pytest.raises(RecordError, match="wrong_type"):
        TRUST.verify(record, type_=GRANT, role="approval-issuer")
    relabelled = record | {"type": GRANT}
    with pytest.raises(RecordError, match="bad_signature"):
        TRUST.verify(relabelled, type_=GRANT, role="approval-issuer")


def test_duplicate_json_keys_and_floats_are_refused() -> None:
    with pytest.raises(RecordError, match="malformed"):
        strict_loads('{"a": 1, "a": 2}')
    with pytest.raises(ValueError, match="floating-point"):
        ISSUER.sign("x", {"amount": 1.5})


def test_trust_file_round_trip() -> None:
    copied = Trust.from_doc(json.loads(json.dumps(TRUST.to_doc())))
    assert verify_grants([approval()], copied).approval.approver == "alex"
    with pytest.raises(ValueError, match="unknown role"):
        Trust.from_doc({"root": {}})
    assert "PrivateKey" not in repr(ISSUER)
