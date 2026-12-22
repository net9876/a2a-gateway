"""Mock billing service: the last check before money, single use, receipts, review (GRT-003,
RCP-001, REV-001).

The service trusts no summary from an agent. It verifies the human approval, every child grant
and the gateway's signed handoff itself, with its own keys and its own policy, and compares
them with the payment on record. Then one of three things happens:

- **DENY**: tampering, replay, expiry, mismatch, over a limit. Final. Nobody can review it.
- **PENDING_REVIEW**: everything is valid but the supporting case is missing or not verifiable.
  Nothing is executed; a signed-in reviewer supplies the evidence or rejects.
- **ALLOW**: the approval is consumed, then the ledger is asked, then a receipt is issued.

Single use: ``demo_approval_use`` has the original approval's ID as its primary key, written in
the transaction that claims the operation and before the ledger is called. Child grants,
retries, parallel requests, other replicas and reviews all meet at that row.

If the ledger does not answer, the outcome is ``unknown``, the approval stays consumed and only
:meth:`BillingService.reconcile` can settle it. It never executes a refund.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import JSON, String, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from a2agw.grants.decision import DECISION, sign_decision, verify_handoff
from a2agw.grants.model import (
    Approval,
    Denied,
    Effective,
    LocalPolicy,
    Operation,
    authorize,
    verify_grants,
)
from a2agw.grants.signed import Record, RecordError, Signer, Trust
from a2agw.store.db import sessionmaker, transaction
from refund_demo.identity import REVIEWER, TestIdp
from refund_demo.ledger import Entry, LedgerDeclined, LedgerTimeout, MockLedger
from refund_demo.receipts import payee_ref
from refund_demo.trace import RECEIPT, SERVICE, TRACE_ID, TraceEvent, TraceStore, now_iso

log = logging.getLogger("refund_demo.billing")


class Base(DeclarativeBase):
    pass


class ApprovalUseRow(Base):
    __tablename__ = "demo_approval_use"
    approval_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    operation_id: Mapped[str] = mapped_column(String(128))
    used_at: Mapped[str] = mapped_column(String(40))


class OperationRow(Base):
    """``request`` holds the grants, because a held request is verified again before it runs.
    It stays in this database: no endpoint, event or receipt returns it."""

    __tablename__ = "demo_operation"
    operation_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64))
    approval_id: Mapped[str] = mapped_column(String(128))
    trace_id: Mapped[str] = mapped_column(String(32))
    requester: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16))
    """held, executing, executed, not_executed, unknown, denied"""
    reason_code: Mapped[str] = mapped_column(String(64))
    request: Mapped[dict[str, Any]] = mapped_column(JSON)
    decision: Mapped[dict[str, Any]] = mapped_column(JSON)
    receipt: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    review_id: Mapped[str | None] = mapped_column(String(64), default=None)


class ReviewRow(Base):
    __tablename__ = "demo_review"
    review_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    operation_id: Mapped[str] = mapped_column(String(128), unique=True)
    state: Mapped[str] = mapped_column(String(16))
    """pending, approved, rejected, denied (failed its second verification)"""
    reason_code: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[str] = mapped_column(String(40))
    reviewer: Mapped[str | None] = mapped_column(String(128), default=None)
    reviewed_at: Mapped[str | None] = mapped_column(String(40), default=None)
    note: Mapped[str | None] = mapped_column(String(500), default=None)
    evidence_ref: Mapped[str | None] = mapped_column(String(128), default=None)


class ReviewRefused(Exception):
    """The reviewer's action was not accepted; the review is unchanged."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _Hold(Exception):
    def __init__(self, code: str) -> None:
        self.code = code


@dataclass(frozen=True, slots=True)
class Result:
    decision: Literal["ALLOW", "DENY", "PENDING_REVIEW"]
    reason_code: str
    outcome: str
    """executed, not_executed, unknown, in_progress; ``none`` when nothing was attempted."""
    decision_record: Record
    receipt: Record | None = None
    review_id: str | None = None

    def to_doc(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "reason_code": self.reason_code,
            "outcome": self.outcome,
            "decision_record": self.decision_record,
            "receipt": self.receipt,
            "review_id": self.review_id,
        }


@dataclass(frozen=True, slots=True)
class _Verified:
    operation: Operation
    grant: Effective
    chain_root: str
    trace_id: str
    passed: tuple[str, ...] = ()

    @property
    def approval(self) -> Approval:
        return self.grant.approval


def _stored(row: OperationRow) -> Result:
    if row.state == "held":
        return Result(
            "PENDING_REVIEW", row.reason_code, "none", row.decision, review_id=row.review_id
        )
    if row.state == "denied":
        return Result("DENY", row.reason_code, "none", row.decision, review_id=row.review_id)
    outcome = "in_progress" if row.state == "executing" else row.state
    return Result("ALLOW", row.reason_code, outcome, row.decision, row.receipt, row.review_id)


class BillingService:
    def __init__(
        self,
        engine: AsyncEngine,
        ledger: MockLedger,
        *,
        trust: Trust,
        signer: Signer,
        policy: LocalPolicy,
        idp: TestIdp,
        store: TraceStore,
        cases: dict[str, str],
    ) -> None:
        """``cases``: supporting case reference to the payment it is about."""
        self._engine = engine
        self._sessions = sessionmaker(engine)
        self._ledger = ledger
        self._trust = trust
        self._signer = signer
        self._policy = policy
        self._idp = idp
        self._store = store
        self._cases = cases

    async def create(self) -> None:
        async with self._engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    # ---- requests from agents ------------------------------------------------------------

    async def submit(self, requester: str, body: Any, trace_id: str | None = None) -> Result:
        """``requester`` is the agent the service authenticated, not a name in the body."""
        doc: dict[str, Any] = body if isinstance(body, dict) else {}
        trace = self._trace_of(doc.get("handoff"), trace_id)
        self._store.add(
            TraceEvent(trace_id=trace, component=SERVICE, event="service.reached", actor=requester)
        )
        operation: Operation | None = None
        verified: _Verified | None = None
        passed: list[str] = []
        try:
            operation = Operation.parse(doc.get("operation"))
            verified = await self._verify(requester, operation, doc, trace, passed)
            async with self._sessions() as s:
                # The use first: both rows are written together, so a parallel copy of this
                # request cannot look like a replay when it commits between the two reads.
                used = await s.get(ApprovalUseRow, verified.approval.approval_id)
                row = await s.get(OperationRow, operation.operation_id)
            if row is not None:  # a retry: answer with what happened, never act again
                return self._repeat(row, verified)
            if used is not None:
                raise Denied("approval_already_used", verified.approval)
            passed.append("not used before")
            self._check_evidence(operation.case_ref, verified)
            passed.append("supporting evidence")
        except Denied as e:
            return self._deny(requester, trace, operation, e, verified, passed)
        except _Hold as h:
            assert verified is not None
            return await self._hold(requester, verified, doc, h.code)
        return await self._execute(requester, verified, doc, evidence=operation.case_ref)

    def _trace_of(self, handoff: Any, claimed: str | None) -> str:
        """The trace the gateway signed; a claimed one only if there is no valid handoff."""
        try:
            _, p = self._trust.verify(handoff, type_=DECISION, role="gateway")
            claimed = p.get("trace_id") or claimed
        except RecordError:
            pass
        return claimed if claimed and TRACE_ID.fullmatch(claimed) else uuid.uuid4().hex

    async def _verify(
        self,
        requester: str,
        operation: Operation,
        doc: dict[str, Any],
        trace: str,
        passed: list[str],
    ) -> _Verified:
        """Everything that must hold before a side effect. Runs again when a review resumes."""
        grant = verify_grants(doc.get("grants"), self._trust)
        passed.append("signatures and expiry")
        if grant.leaf.delegate != requester:
            raise Denied("holder_mismatch", grant.approval)
        passed.append("authorized agents")
        authorize(operation, grant, self._policy, passed)
        handoff = verify_handoff(
            doc.get("handoff"),
            self._trust,
            operation=operation,
            grant=grant,
            presenter=requester,
        )
        passed.append("gateway decision")
        payment = await self._ledger.payment(operation.payment_id)
        if payment is None:
            raise Denied("payment_unknown", grant.approval)
        if payment.customer_id != operation.customer_id:
            raise Denied("customer_mismatch", grant.approval)
        if payment.currency != operation.currency:
            raise Denied("currency_mismatch", grant.approval)
        passed.append("payment on record")
        return _Verified(operation, grant, handoff["chain_root"], trace, tuple(passed))

    def _check_evidence(self, case_ref: str | None, v: _Verified) -> None:
        if case_ref is None:
            raise _Hold("evidence_missing")
        payment = self._cases.get(case_ref)
        if payment is None:
            raise _Hold("evidence_unverified")
        if payment != v.operation.payment_id:
            raise Denied("evidence_mismatch", v.approval)

    @staticmethod
    def _repeat(row: OperationRow, v: _Verified) -> Result:
        if row.digest != v.operation.digest or row.approval_id != v.approval.approval_id:
            raise Denied("operation_conflict", v.approval)
        return _stored(row)

    # ---- decisions -----------------------------------------------------------------------

    def _record_decision(self, record: Record) -> None:
        """The event says what was signed, nothing more."""
        p = record["payload"]
        self._store.add(
            TraceEvent(
                trace_id=p["trace_id"],
                component=SERVICE,
                event="service.decision",
                decision=p["decision"],
                reason_code=p["reason_code"],
                actor=p["caller"],
                chain_root=p.get("chain_root"),
                approval_id=p.get("approval_id"),
                grant_ref=p.get("grant_ref"),
                operation_id=p.get("operation_id"),
                payment_id=p.get("payment_id"),
                requested_minor=p.get("requested_minor"),
                limit_minor=p.get("limit_minor"),
                currency=p.get("currency"),
                review_id=p.get("review_id"),
                record=record,
            )
        )

    def _sign(
        self,
        decision: Literal["ALLOW", "DENY", "PENDING_REVIEW"],
        code: str,
        requester: str,
        trace: str,
        operation: Operation | None,
        approval: Approval | None,
        verified: _Verified | None,
        review_id: str | None = None,
        passed: list[str] | None = None,
    ) -> Record:
        return sign_decision(
            self._signer,
            enforcement_point=SERVICE,
            decision=decision,
            reason_code=code,
            trace_id=trace,
            chain_root=verified.chain_root if verified else None,
            caller=requester,
            target=SERVICE,
            operation=operation,
            approval=approval,
            grant=verified.grant if verified else None,
            passed=passed if passed is not None else list(verified.passed) if verified else [],
            extra={"review_id": review_id},
        )

    def _deny(
        self,
        requester: str,
        trace: str,
        operation: Operation | None,
        e: Denied,
        verified: _Verified | None,
        passed: list[str] | None = None,
    ) -> Result:
        record = self._sign(
            "DENY", e.code, requester, trace, operation, e.approval, verified, passed=passed
        )
        self._record_decision(record)
        return Result("DENY", e.code, "none", record)

    async def _hold(self, requester: str, v: _Verified, doc: dict[str, Any], code: str) -> Result:
        review_id = f"rev_{uuid.uuid4().hex}"
        record = self._sign(
            "PENDING_REVIEW",
            code,
            requester,
            v.trace_id,
            v.operation,
            v.approval,
            v,
            review_id,
        )
        try:
            async with transaction(self._sessions) as s:
                await s.execute(
                    insert(OperationRow).values(
                        **self._row(requester, v, doc, record),
                        state="held",
                        reason_code=code,
                        review_id=review_id,
                    )
                )
                await s.execute(
                    insert(ReviewRow).values(
                        review_id=review_id,
                        operation_id=v.operation.operation_id,
                        state="pending",
                        reason_code=code,
                        created_at=now_iso(),
                    )
                )
        except IntegrityError:  # a parallel copy of the same request is already held
            return await self._lost(requester, v)
        self._record_decision(record)
        self._review_event(v, review_id, "review.opened", reason_code=code)
        return Result("PENDING_REVIEW", code, "none", record, review_id=review_id)

    @staticmethod
    def _row(requester: str, v: _Verified, doc: dict[str, Any], record: Record) -> dict[str, Any]:
        return {
            "operation_id": v.operation.operation_id,
            "digest": v.operation.digest,
            "approval_id": v.approval.approval_id,
            "trace_id": v.trace_id,
            "requester": requester,
            "request": {k: doc.get(k) for k in ("operation", "grants", "handoff")},
            "decision": record,
        }

    async def _lost(self, requester: str, v: _Verified) -> Result:
        """Another request took the operation or the approval first."""
        async with self._sessions() as s:
            row = await s.get(OperationRow, v.operation.operation_id)
        try:
            if row is None:
                raise Denied("approval_already_used", v.approval)
            return self._repeat(row, v)
        except Denied as e:
            return self._deny(requester, v.trace_id, v.operation, e, v)

    # ---- execution -----------------------------------------------------------------------

    async def _execute(
        self,
        requester: str,
        v: _Verified,
        doc: dict[str, Any],
        *,
        evidence: str | None,
        review_id: str | None = None,
    ) -> Result:
        op, approval = v.operation, v.approval
        done = [*v.passed, "not used before", "supporting evidence"]
        # Signed first and stored with the claim; the event is written only if the claim wins.
        record = self._sign(
            "ALLOW", "authorized", requester, v.trace_id, op, approval, v, review_id, done
        )
        try:
            async with transaction(self._sessions) as s:
                await s.execute(
                    insert(ApprovalUseRow).values(
                        approval_id=approval.approval_id,
                        operation_id=op.operation_id,
                        used_at=now_iso(),
                    )
                )
                if review_id is None:
                    await s.execute(
                        insert(OperationRow).values(
                            **self._row(requester, v, doc, record),
                            state="executing",
                            reason_code="authorized",
                        )
                    )
                else:
                    claimed = await s.execute(
                        update(OperationRow)
                        .where(
                            OperationRow.operation_id == op.operation_id,
                            OperationRow.state == "held",
                        )
                        .values(state="executing", reason_code="authorized", decision=record)
                    )
                    if claimed.rowcount != 1:  # pyright: ignore[reportAttributeAccessIssue]
                        raise IntegrityError("held operation is gone", None, ValueError())
        except IntegrityError:
            if review_id is not None:
                return await self._lost_review(requester, v, review_id)
            return await self._lost(requester, v)
        self._record_decision(record)

        entry: Entry | None = None
        try:
            entry = await self._ledger.refund(
                operation_id=op.operation_id,
                approval_id=approval.approval_id,
                payment_id=op.payment_id,
                amount_minor=op.amount_minor,
                currency=op.currency,
            )
            outcome, code = "executed", "refund_executed"
        except LedgerDeclined:
            outcome, code = "not_executed", "refund_declined"
        except LedgerTimeout:
            outcome, code = "unknown", "outcome_unknown"
        receipt = await self._receipt(v, record, outcome, code, entry, evidence, review_id)
        return Result("ALLOW", code, outcome, record, receipt, review_id)

    async def _receipt(
        self,
        v: _Verified,
        decision: Record,
        outcome: str,
        code: str,
        entry: Entry | None,
        evidence: str | None,
        review_id: str | None,
        supersedes: str | None = None,
    ) -> Record:
        op, approval = v.operation, v.approval
        payload: dict[str, Any] = {
            "receipt_id": f"rcp_{uuid.uuid4().hex}",
            "approval_id": approval.approval_id,
            "approval_ref": approval.ref,
            "grant_ref": v.grant.leaf.ref,
            "decision_id": decision["payload"]["decision_id"],
            "trace_id": v.trace_id,
            "operation_id": op.operation_id,
            "operation_digest": op.digest,
            "payment_id": op.payment_id,
            "payee_ref": payee_ref(op.customer_id),
            "currency": op.currency,
            "approved_minor": approval.limit_minor,
            "limit_minor": v.grant.leaf.limit_minor,
            "requested_minor": op.amount_minor,
            "outcome": outcome,
            "reason_code": code,
            "ledger_entry": entry.to_doc() if entry else None,
            "evidence_ref": evidence,
            "review_id": review_id,
            "supersedes": supersedes,
            "issued_at": now_iso(),
        }
        receipt = self._signer.sign(
            RECEIPT, {k: value for k, value in payload.items() if value is not None}
        )
        async with transaction(self._sessions) as s:
            await s.execute(
                update(OperationRow)
                .where(OperationRow.operation_id == op.operation_id)
                .values(state=outcome, reason_code=code, receipt=receipt)
            )
        self._store.add(
            TraceEvent(
                trace_id=v.trace_id,
                component=SERVICE,
                event="receipt.issued",
                reason_code=code,
                chain_root=v.chain_root,
                approval_id=approval.approval_id,
                operation_id=op.operation_id,
                payment_id=op.payment_id,
                receipt_id=payload["receipt_id"],
                review_id=review_id,
                requested_minor=op.amount_minor,
                currency=op.currency,
                outcome=outcome,
                evidence_ref=evidence,
                record=receipt,
            )
        )
        return receipt

    async def result(self, operation_id: str) -> Result | None:
        async with self._sessions() as s:
            row = await s.get(OperationRow, operation_id)
        return _stored(row) if row is not None else None

    async def reconcile(self, operation_id: str) -> Result:
        """Settle an unknown outcome, or one left behind by a crash, from the ledger alone.

        If the ledger has no entry it gets a tombstone first, so a refund that is still on its
        way cannot be recorded later. The approval stays used either way."""
        async with self._sessions() as s:
            row = await s.get(OperationRow, operation_id)
            use = await s.scalar(
                select(ApprovalUseRow).where(ApprovalUseRow.operation_id == operation_id)
            )
        if row is None or use is None or row.state not in ("unknown", "executing"):
            raise ValueError("nothing to reconcile")
        operation = Operation.parse(row.request["operation"])
        entry = await self._ledger.void(
            operation_id=operation_id,
            approval_id=row.approval_id,
            payment_id=operation.payment_id,
            currency=operation.currency,
        )
        done = entry.kind == "refund"
        # Verified when it was claimed. The grant may have expired since; the facts have not.
        issued = row.decision["payload"]["iat"]
        v = _Verified(
            operation,
            verify_grants(row.request["grants"], self._trust, now=issued),
            row.decision["payload"]["chain_root"],
            row.trace_id,
        )
        previous = row.receipt["payload"] if row.receipt else {}
        receipt = await self._receipt(
            v,
            row.decision,
            "executed" if done else "not_executed",
            "refund_executed" if done else "reconciled_not_executed",
            entry if done else None,
            previous.get("evidence_ref") or operation.case_ref,
            row.review_id,
            supersedes=previous.get("receipt_id"),
        )
        p = receipt["payload"]
        return Result("ALLOW", p["reason_code"], p["outcome"], row.decision, receipt, row.review_id)

    # ---- human review --------------------------------------------------------------------

    def _review_event(
        self,
        v: _Verified,
        review_id: str,
        event: str,
        *,
        reason_code: str | None = None,
        reviewer: str | None = None,
        note: str | None = None,
        evidence: str | None = None,
    ) -> None:
        self._store.add(
            TraceEvent(
                trace_id=v.trace_id,
                component=SERVICE,
                event=event,
                reason_code=reason_code,
                actor=reviewer,
                approval_id=v.approval.approval_id,
                operation_id=v.operation.operation_id,
                payment_id=v.operation.payment_id,
                requested_minor=v.operation.amount_minor,
                currency=v.operation.currency,
                review_id=review_id,
                note=note,
                evidence_ref=evidence,
            )
        )

    async def reviews(self, token: str | None) -> list[dict[str, Any]]:
        """The open queue, for a signed-in reviewer. Shows references, never the grants."""
        self._idp.person(token, REVIEWER)
        async with self._sessions() as s:
            rows = await s.execute(
                select(ReviewRow, OperationRow)
                .join(OperationRow, OperationRow.operation_id == ReviewRow.operation_id)
                .where(ReviewRow.state == "pending")
                .order_by(ReviewRow.created_at)
            )
            return [
                {
                    "review_id": r.review_id,
                    "created_at": r.created_at,
                    "reason_code": r.reason_code,
                    "trace_id": o.trace_id,
                    "operation_id": o.operation_id,
                    "payment_id": o.request["operation"]["payment_id"],
                    "requested_minor": o.request["operation"]["amount_minor"],
                    "currency": o.request["operation"]["currency"],
                }
                for r, o in rows.all()
            ]

    async def review(
        self,
        token: str | None,
        review_id: str,
        *,
        approve: bool,
        reason: str,
        evidence_ref: str | None = None,
    ) -> Result:
        """Approve with evidence, or reject. Approval supplies what was missing and nothing
        else: every check runs again, so it cannot revive an expired or used approval."""
        person = self._idp.person(token, REVIEWER)
        if not reason.strip():
            raise ReviewRefused("reason_required")
        async with self._sessions() as s:
            review = await s.get(ReviewRow, review_id)
            row = await s.get(OperationRow, review.operation_id) if review else None
        if review is None or row is None:
            raise ReviewRefused("review_not_found")
        if review.state not in ("pending", "approved"):
            raise ReviewRefused("review_closed")
        doc = row.request
        operation = Operation.parse(doc["operation"])
        issued = row.decision["payload"]["iat"]
        # As verified when it was held: for the events only, not for the decision to run it.
        held = _Verified(
            operation,
            verify_grants(doc["grants"], self._trust, now=issued),
            row.decision["payload"]["chain_root"],
            row.trace_id,
        )
        if person.subject == held.approval.approver:
            raise ReviewRefused("reviewer_is_approver")
        if review.state == "approved":
            if not approve:
                raise ReviewRefused("review_closed")
            if row.state != "held":  # the other reviewer's approval is running or has run
                return _stored(row)
            evidence_ref = review.evidence_ref  # resume after a crash, with what was approved
        note = reason.strip()[:500]

        if not approve:
            if not await self._close(review_id, "rejected", person.subject, note, evidence_ref):
                raise ReviewRefused("review_closed")
            self._review_event(
                held, review_id, "review.rejected", reviewer=person.subject, note=note
            )
            e = Denied("rejected_by_reviewer", held.approval)
            return await self._deny_held(row, held, e, review_id)

        if evidence_ref is None or self._cases.get(evidence_ref) != operation.payment_id:
            self._review_event(
                held,
                review_id,
                "review.evidence_refused",
                reason_code="evidence_unverified",
                reviewer=person.subject,
                note=note,
            )
            raise ReviewRefused("evidence_unverified")
        try:
            verified = await self._verify(row.requester, operation, doc, row.trace_id, [])
        except Denied as e:
            if not await self._close(review_id, "denied", person.subject, note, evidence_ref):
                raise ReviewRefused("review_closed") from None
            return await self._deny_held(row, held, e, review_id)
        if review.state == "pending" and await self._close(
            review_id, "approved", person.subject, note, evidence_ref
        ):
            self._review_event(
                held,
                review_id,
                "review.approved",
                reviewer=person.subject,
                note=note,
                evidence=evidence_ref,
            )
        elif review.state == "pending":  # another reviewer was faster
            async with self._sessions() as s:
                now = await s.get(ReviewRow, review_id)
                current = await s.get(OperationRow, row.operation_id)
            if now is None or current is None or now.state != "approved":
                raise ReviewRefused("review_closed")
            return _stored(current)
        return await self._execute(
            row.requester, verified, doc, evidence=evidence_ref, review_id=review_id
        )

    async def _close(
        self, review_id: str, state: str, reviewer: str, note: str, evidence: str | None
    ) -> bool:
        """Move a review out of ``pending``; exactly one caller can."""
        async with transaction(self._sessions) as s:
            changed = await s.execute(
                update(ReviewRow)
                .where(ReviewRow.review_id == review_id, ReviewRow.state == "pending")
                .values(
                    state=state,
                    reviewer=reviewer,
                    reviewed_at=now_iso(),
                    note=note,
                    evidence_ref=evidence,
                )
            )
            return changed.rowcount == 1  # pyright: ignore[reportAttributeAccessIssue]

    async def _deny_held(
        self, row: OperationRow, held: _Verified, e: Denied, review_id: str
    ) -> Result:
        record = self._sign(
            "DENY",
            e.code,
            row.requester,
            held.trace_id,
            held.operation,
            held.approval,
            held,
            review_id,
        )
        async with transaction(self._sessions) as s:
            await s.execute(
                update(OperationRow)
                .where(OperationRow.operation_id == row.operation_id, OperationRow.state == "held")
                .values(state="denied", reason_code=e.code, decision=record)
            )
        self._record_decision(record)
        return Result("DENY", e.code, "none", record, review_id=review_id)

    async def _lost_review(self, requester: str, v: _Verified, review_id: str) -> Result:
        async with self._sessions() as s:
            row = await s.get(OperationRow, v.operation.operation_id)
        assert row is not None
        if row.state != "held":
            return _stored(row)
        # Still held, so the approval itself was used by another operation meanwhile.
        return await self._deny_held(row, v, Denied("approval_already_used", v.approval), review_id)
