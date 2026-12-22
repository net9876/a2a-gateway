"""Approvals, child grants and operations: issuing, narrowing and verifying (GRT-001).

A trusted approval issuer signs what a human approved (``a2agw.approval/1``) and names one
agent as its delegate. That agent may pass a narrower right on by signing a child grant
(``a2agw.grant/1``) that holds the digest of its parent. A child states only a delegate, a
limit and an expiry; the action, payment, customer, currency, reason, audience and chain root
exist only in the approval, so a child has no way to change them.

:func:`verify_grants` returns the effective right, :func:`authorize` checks one operation
against it and against local policy. Both raise :class:`Denied` with a reason code.
"""

from __future__ import annotations

import re
import time
import uuid
from collections.abc import Sequence
from dataclasses import asdict, dataclass, fields
from typing import Any, cast

from a2agw.grants.signed import Record, RecordError, Signer, Trust, digest

APPROVAL = "a2agw.approval/1"
GRANT = "a2agw.grant/1"
SKEW_SECONDS = 30
MAX_GRANTS = 8

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_CURRENCY = re.compile(r"[A-Z]{3}")


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


@dataclass(frozen=True, slots=True)
class Operation:
    """One protected operation, exactly as it will be executed."""

    operation_id: str
    action: str
    payment_id: str
    customer_id: str
    amount_minor: int
    currency: str
    reason: str
    case_ref: str | None = None
    """Supporting evidence, checked by the service that executes the operation."""

    @classmethod
    def parse(cls, doc: Any) -> Operation:
        names = {f.name for f in fields(cls)}
        if not isinstance(doc, dict):
            raise Denied("operation_malformed")
        d = cast(dict[str, Any], doc)
        if not (names - {"case_ref"} <= set(d) <= names):
            raise Denied("operation_malformed")
        texts = [d[k] for k in names - {"amount_minor", "case_ref"}]
        if d.get("case_ref") is not None:
            texts.append(d["case_ref"])
        if not all(isinstance(t, str) and _ID.fullmatch(t) for t in texts):
            raise Denied("operation_malformed")
        if not _is_int(d["amount_minor"]) or d["amount_minor"] <= 0:
            raise Denied("operation_malformed")
        if not _CURRENCY.fullmatch(d["currency"]):
            raise Denied("operation_malformed")
        return cls(**d)

    def to_doc(self) -> dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v is not None}

    @property
    def digest(self) -> str:
        return digest(self.to_doc())


@dataclass(frozen=True, slots=True)
class Approval:
    """What the human approved. Immutable: ``ref`` is the digest of the signed record."""

    approval_id: str
    action: str
    payment_id: str
    customer_id: str
    limit_minor: int
    currency: str
    reason: str
    audience: str
    delegate: str
    chain_root: str
    max_redelegations: int
    approver: str
    """Subject the issuer authenticated. Never taken from the caller."""
    iat: int
    exp: int
    issuer: str = ""
    ref: str = ""


class Denied(Exception):
    """A hard refusal. ``approval`` is set only once the approval's own signature was verified,
    so a refusal never presents a forged approval as a real one."""

    def __init__(self, code: str, approval: Approval | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.approval = approval


_APPROVAL_FIELDS = frozenset(f.name for f in fields(Approval)) - {"issuer", "ref"}
_APPROVAL_INTS = frozenset({"limit_minor", "max_redelegations", "iat", "exp"})
_GRANT_FIELDS = frozenset(
    {"parent", "approval_id", "delegate", "limit_minor", "redelegations_left", "iat", "exp"}
)
_GRANT_INTS = frozenset({"limit_minor", "redelegations_left", "iat", "exp"})


@dataclass(frozen=True, slots=True)
class Hop:
    delegate: str
    limit_minor: int
    exp: int
    ref: str


@dataclass(frozen=True, slots=True)
class Effective:
    """The right that is left at the end of a verified list of grants."""

    approval: Approval
    hops: tuple[Hop, ...]

    @property
    def leaf(self) -> Hop:
        return self.hops[-1]

    @property
    def delegates(self) -> tuple[str, ...]:
        return tuple(h.delegate for h in self.hops)


@dataclass(frozen=True, slots=True)
class LocalPolicy:
    """The enforcing component's own limits; a grant can never exceed them."""

    action: str
    audience: str
    max_amount_minor: int
    currencies: frozenset[str]


def issue_approval(
    signer: Signer,
    operation: Operation,
    *,
    approver: str,
    limit_minor: int,
    audience: str,
    delegate: str,
    chain_root: str,
    ttl_seconds: int,
    max_redelegations: int = 1,
    now: float | None = None,
) -> Record:
    """Called by an approval issuer only, after it has authenticated ``approver``."""
    issued = int(time.time() if now is None else now)
    return signer.sign(
        APPROVAL,
        {
            "approval_id": f"apr_{uuid.uuid4().hex}",
            "action": operation.action,
            "payment_id": operation.payment_id,
            "customer_id": operation.customer_id,
            "limit_minor": limit_minor,
            "currency": operation.currency,
            "reason": operation.reason,
            "audience": audience,
            "delegate": delegate,
            "chain_root": chain_root,
            "max_redelegations": max_redelegations,
            "approver": approver,
            "iat": issued,
            "exp": issued + ttl_seconds,
        },
    )


def narrow(
    signer: Signer,
    grants: Sequence[Record],
    *,
    delegate: str,
    limit_minor: int | None = None,
    ttl_seconds: int | None = None,
    now: float | None = None,
) -> list[Record]:
    """``grants`` plus a child for ``delegate``, never wider than its parent. ``signer`` is the
    agent the parent names. A verifier checks all of this again; nothing here is trusted."""
    parent = grants[-1]
    payload = parent["payload"]
    issued = int(time.time() if now is None else now)
    limit, exp = payload["limit_minor"], payload["exp"]
    left = payload.get("redelegations_left", payload.get("max_redelegations", 0))
    child = signer.sign(
        GRANT,
        {
            "parent": digest(parent),
            "approval_id": payload["approval_id"],
            "delegate": delegate,
            "limit_minor": limit if limit_minor is None else min(limit, limit_minor),
            "redelegations_left": max(left - 1, 0),
            "iat": issued,
            "exp": exp if ttl_seconds is None else min(exp, issued + ttl_seconds),
        },
    )
    return [*grants, child]


def _shape(payload: dict[str, Any], names: frozenset[str], ints: frozenset[str]) -> bool:
    return set(payload) == names and all(
        (_is_int(payload[k]) and payload[k] >= 0) if k in ints else isinstance(payload[k], str)
        for k in names
    )


def _approval(record: Any, trust: Trust, now: float) -> Approval:
    try:
        issuer, p = trust.verify(record, type_=APPROVAL, role="approval-issuer")
    except RecordError as e:
        codes = {"bad_signature": "approval_forged", "untrusted_issuer": "approval_untrusted"}
        raise Denied(codes.get(e.code, "authorization_malformed")) from None
    if not _shape(p, _APPROVAL_FIELDS, _APPROVAL_INTS):
        raise Denied("authorization_malformed")
    approval = Approval(**p, issuer=issuer, ref=digest(record))
    if approval.iat > now + SKEW_SECONDS:
        raise Denied("approval_not_yet_valid", approval)
    if approval.exp <= now:
        raise Denied("approval_expired", approval)
    return approval


def verify_grants(records: Any, trust: Trust, *, now: float | None = None) -> Effective:
    """Verify the approval and every child, parent to leaf."""
    now = time.time() if now is None else now
    if records is None or records == []:
        raise Denied("authorization_missing")
    if not isinstance(records, list) or len(cast(list[Any], records)) > MAX_GRANTS:
        raise Denied("authorization_malformed")
    items = cast(list[Any], records)
    approval = _approval(items[0], trust, now)
    hops = [Hop(approval.delegate, approval.limit_minor, approval.exp, approval.ref)]
    left = approval.max_redelegations
    for record in items[1:]:
        parent = hops[-1]
        try:
            signer, p = trust.verify(record, type_=GRANT, role="agent")
        except RecordError as e:
            code = "authorization_malformed" if e.code == "malformed" else "grant_forged"
            raise Denied(code, approval) from None
        if set(p) != _GRANT_FIELDS:
            raise Denied("grant_scope_change", approval)
        if not _shape(p, _GRANT_FIELDS, _GRANT_INTS):
            raise Denied("authorization_malformed", approval)
        if p["parent"] != parent.ref or p["approval_id"] != approval.approval_id:
            raise Denied("grant_unlinked", approval)
        if signer != parent.delegate:
            raise Denied("holder_mismatch", approval)
        if left < 1:
            raise Denied("redelegation_not_allowed", approval)
        if (
            p["limit_minor"] > parent.limit_minor
            or p["exp"] > parent.exp
            or p["redelegations_left"] > left - 1
        ):
            raise Denied("grant_widened", approval)
        if p["exp"] <= now:
            raise Denied("grant_expired", approval)
        left = p["redelegations_left"]
        hops.append(Hop(p["delegate"], p["limit_minor"], p["exp"], digest(record)))
    return Effective(approval, tuple(hops))


def authorize(
    op: Operation, grant: Effective, policy: LocalPolicy, passed: list[str] | None = None
) -> None:
    """The operation against the intersection of the grant and local policy. The name of every
    check that passed is added to ``passed``, so a decision can state what was checked."""
    a = grant.approval
    checks = (
        (op.action == a.action == policy.action, "action", "action_mismatch"),
        (a.audience == policy.audience, "service", "audience_mismatch"),
        (op.payment_id == a.payment_id, "payment", "payment_mismatch"),
        (op.customer_id == a.customer_id, "customer", "customer_mismatch"),
        (op.currency == a.currency, "currency", "currency_mismatch"),
        (op.reason == a.reason, "reason", "reason_mismatch"),
        (op.currency in policy.currencies, "currency policy", "currency_not_allowed"),
        (op.amount_minor <= grant.leaf.limit_minor, "approved amount", "amount_exceeds_grant"),
        (op.amount_minor <= policy.max_amount_minor, "amount policy", "amount_exceeds_policy"),
    )
    for ok, name, code in checks:
        if not ok:
            raise Denied(code, a)
        if passed is not None:
            passed.append(name)
