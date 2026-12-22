"""Delegated refunds end to end: gateway, agents, billing service, ledger (GRT-002, GRT-003,
RCP-001, REV-001). Every refusal is checked against the ledger, not only against the answer."""

from __future__ import annotations

import json
import os
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import anyio
import pytest
from refund_demo.agents import Outgoing, Script, answer_text, call_agent
from refund_demo.billing import BillingService, Result, ReviewRefused
from refund_demo.identity import APPROVER, REVIEWER, SignInError
from refund_demo.ledger import Entry, LedgerTimeout, MockLedger
from refund_demo.receipts import verify_receipt
from refund_demo.trace import BILLING, GATEWAY, REPORTING, SERVICE
from refund_demo.world import DESK, PAYMENT, World, build, refund

from a2agw.grants.decision import AUTHORIZATION_KEY, HANDOFF_KEY
from a2agw.grants.model import issue_approval, narrow
from a2agw.grants.signed import Record, Signer

Make = Callable[..., Awaitable[World]]


@pytest.fixture
async def make(tmp_path: Path) -> AsyncIterator[Make]:
    worlds: list[World] = []

    async def _make(**kwargs: Any) -> World:
        root = tmp_path / str(len(worlds))
        root.mkdir()
        url = os.environ.get("A2AGW_TEST_DATABASE_URL")
        if url:
            await _drop(url)
            kwargs.setdefault("database_url", url)
        w = await build(root, **kwargs)
        worlds.append(w)
        return w

    yield _make
    for w in worlds:
        await w.aclose()


async def _drop(url: str) -> None:
    from refund_demo.billing import Base

    from a2agw.store.db import make_engine

    engine = make_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


async def refunded(w: World) -> int:
    payment = await w.ledger.payment(PAYMENT.payment_id)
    assert payment is not None
    entries = await w.ledger.entries(PAYMENT.payment_id)
    assert payment.refunded_minor == sum(e.amount_minor for e in entries)
    return payment.refunded_minor


def decisions(w: World, trace_id: str) -> list[tuple[str, str | None, str | None]]:
    return [
        (e.component, e.decision, e.reason_code)
        for e in w.store.read(trace_id)
        if e.record is not None and e.event != "receipt.issued"
    ]


def components(w: World, trace_id: str) -> set[str]:
    return {e.component for e in w.store.read(trace_id)}


async def direct(w: World, *, attempt: int = 10_000, **changes: Any) -> dict[str, Any]:
    """A valid request body for the billing service, as the billing agent would hold it."""
    seen: list[dict[str, Any]] = []

    def capture(body: dict[str, Any]) -> None:
        seen.append(json.loads(json.dumps(body)))
        body.clear()  # the service gets nothing usable, so nothing is consumed

    script = Script(refund(attempt, **changes), approved_minor=attempt, billing_tamper=capture)
    await w.run(script)
    return seen[0]


# ---- the accepted path --------------------------------------------------------------------


@pytest.mark.req("GRT-002")
async def test_a_valid_approval_pays_once(make: Make) -> None:
    w = await make()
    run = await w.run(Script(refund()))
    assert "refunded (refund_executed)" in answer_text(run.answer)
    assert await refunded(w) == 10_000
    assert decisions(w, run.trace_id) == [
        (GATEWAY, "ALLOW", "authorized"),
        (SERVICE, "ALLOW", "authorized"),
    ]
    assert {GATEWAY, REPORTING, BILLING, SERVICE} <= components(w, run.trace_id)


@pytest.mark.req("GRT-001")
@pytest.mark.parametrize(("attempt", "paid"), [(6_000, 6_000), (6_100, 0)])
async def test_a_narrowed_grant_limits_the_billing_agent(
    make: Make, attempt: int, paid: int
) -> None:
    w = await make()
    run = await w.run(Script(refund(), narrow_to=6_000, attempt_minor=attempt))
    assert await refunded(w) == paid
    if not paid:
        assert decisions(w, run.trace_id) == [(GATEWAY, "DENY", "amount_exceeds_grant")]


@pytest.mark.req("GRT-002")
async def test_escalation_to_1000_stops_at_the_gateway(make: Make) -> None:
    w = await make()
    run = await w.run(Script(refund(), attempt_minor=100_000))
    assert "authorization_denied: amount_exceeds_grant" in answer_text(run.answer)
    assert await refunded(w) == 0
    assert decisions(w, run.trace_id) == [(GATEWAY, "DENY", "amount_exceeds_grant")]
    assert not {BILLING, SERVICE} & components(w, run.trace_id)


# ---- refusals at the gateway ----------------------------------------------------------------


def _set(**changes: Any) -> Callable[[Outgoing], None]:
    return lambda out: out.operation.update(changes)


def _drop_grants(out: Outgoing) -> None:
    out.grants = None


def _raise_limit(out: Outgoing) -> None:
    assert out.grants is not None
    out.grants[0]["payload"]["limit_minor"] = 100_000


def _drop_chain(out: Outgoing) -> None:
    del out.headers["A2A-Gateway-Chain"]


def _drop_child(out: Outgoing) -> None:
    assert out.grants is not None
    del out.grants[1:]


@pytest.mark.req("GRT-002")
@pytest.mark.parametrize(
    ("tamper", "code"),
    [
        (_drop_grants, "authorization_missing"),
        (_raise_limit, "approval_forged"),
        (_drop_chain, "chain_root_mismatch"),
        (_drop_child, "holder_mismatch"),
        (_set(payment_id="PAY-9999"), "payment_mismatch"),
        (_set(customer_id="CUST-9999"), "customer_mismatch"),
        (_set(currency="EUR"), "currency_mismatch"),
        (_set(reason="goodwill"), "reason_mismatch"),
        (_set(action="refund.other"), "action_mismatch"),
        (_set(amount_minor=100.5), "operation_malformed"),
    ],
)
async def test_the_gateway_refuses(
    make: Make, tamper: Callable[[Outgoing], None], code: str
) -> None:
    w = await make()
    run = await w.run(Script(refund(), tamper=tamper))
    assert f"authorization_denied: {code}" in answer_text(run.answer)
    assert decisions(w, run.trace_id) == [(GATEWAY, "DENY", code)]
    assert not {BILLING, SERVICE} & components(w, run.trace_id)
    assert await refunded(w) == 0


@pytest.mark.req("GRT-002")
async def test_an_expired_approval_is_refused(make: Make) -> None:
    w = await make()
    run = await w.run(Script(refund(), approval_ttl=0))
    assert decisions(w, run.trace_id) == [(GATEWAY, "DENY", "approval_expired")]
    assert await refunded(w) == 0


@pytest.mark.req("GRT-002")
async def test_an_approval_cannot_move_to_another_chain(make: Make) -> None:
    """A second request presents the approval of the first one on its own, valid chain."""
    w = await make()
    first = await w.run(Script(refund(), attempt_minor=100_000))  # refused, so never used
    stolen = first.script.sent[0].grants

    def swap(out: Outgoing) -> None:
        out.grants = stolen

    second = await w.run(Script(refund(), tamper=swap))
    assert decisions(w, second.trace_id) == [(GATEWAY, "DENY", "chain_root_mismatch")]
    assert await refunded(w) == 0


@pytest.mark.req("GRT-002")
async def test_another_caller_cannot_present_the_grants(make: Make) -> None:
    """The refund desk is allowed to call the billing agent, but holds no grant."""
    w = await make()
    run = await w.run(Script(refund(), attempt_minor=100_000))
    sent = run.script.sent[0]
    answer = await call_agent(
        lambda: w.client(GATEWAY), BILLING, w.app_token(DESK), refund().to_doc(), sent.grants, {}
    )
    assert "chain_root_mismatch" in answer["error"]["message"]
    assert await refunded(w) == 0


@pytest.mark.req("GRT-002")
async def test_a_message_without_an_operation_does_not_reach_a_protected_agent(make: Make) -> None:
    w = await make()
    answer = await call_agent(lambda: w.client(GATEWAY), BILLING, w.app_token(DESK), None, None, {})
    assert "authorization_missing" in answer["error"]["message"]


@pytest.mark.req("GRT-002")
async def test_without_keys_protected_calls_fail_closed_and_others_work(make: Make) -> None:
    w = await make(protected_keys=False)
    run = await w.run(Script(refund()))  # the first, ordinary call still works
    assert "verification_unavailable" in answer_text(run.answer)
    assert await refunded(w) == 0


@pytest.mark.req("GRT-002")
async def test_a_forged_handoff_is_replaced(make: Make) -> None:
    w = await make()
    seen: list[dict[str, Any]] = []
    await w.run(Script(refund(), attempt_minor=100_000))
    run = await w.run(Script(refund(), billing_tamper=lambda b: seen.append(dict(b))))
    sent = run.script.sent[0]
    await call_agent(
        lambda: w.client(GATEWAY),
        BILLING,
        w.app_token(REPORTING),
        sent.operation,
        sent.grants,
        sent.headers,
        extra_metadata={HANDOFF_KEY: '{"forged": true}'},
    )
    assert len(seen) == 2
    assert all(b["handoff"]["iss"] == GATEWAY for b in seen)


# ---- the billing service does not trust the agent -----------------------------------------------


@pytest.mark.req("GRT-003")
@pytest.mark.parametrize(
    ("change", "code"),
    [
        (lambda b: b["operation"].update(amount_minor=100_000), "amount_exceeds_grant"),
        (lambda b: b["operation"].update(amount_minor=9_000), "handoff_mismatch"),
        (lambda b: b["operation"].update(operation_id="op_other"), "handoff_mismatch"),
        (lambda b: b["operation"].update(payment_id="PAY-9999"), "payment_mismatch"),
        (lambda b: b.update(handoff=None), "handoff_missing"),
        (lambda b: b["handoff"]["payload"].update(target="x"), "handoff_invalid"),
        (lambda b: b.update(grants=None), "authorization_missing"),
        (lambda b: b["grants"].pop(), "holder_mismatch"),
        (lambda b: b["grants"][1]["payload"].update(limit_minor=99_999), "grant_forged"),
        (lambda b: b.clear(), "operation_malformed"),
    ],
)
async def test_the_service_refuses_what_the_agent_changed(
    make: Make, change: Callable[[dict[str, Any]], Any], code: str
) -> None:
    w = await make()
    run = await w.run(Script(refund(), billing_tamper=change))
    assert decisions(w, run.trace_id) == [
        (GATEWAY, "ALLOW", "authorized"),
        (SERVICE, "DENY", code),
    ]
    assert await refunded(w) == 0


@pytest.mark.req("GRT-003")
async def test_only_the_named_agent_may_submit(make: Make) -> None:
    w = await make()
    body = await direct(w)
    result = await w.service.submit(REPORTING, body)
    assert (result.decision, result.reason_code) == ("DENY", "holder_mismatch")
    async with w.client(SERVICE) as c:
        assert (await c.post("/refunds", json=body)).status_code == 401
    assert await refunded(w) == 0


@pytest.mark.req("GRT-003")
async def test_the_payment_on_record_is_checked(make: Make) -> None:
    """The human approved a refund whose customer is not the one of the payment."""
    w = await make()
    run = await w.run(Script(refund(customer_id="CUST-9999")))
    assert decisions(w, run.trace_id)[-1] == (SERVICE, "DENY", "customer_mismatch")
    run = await w.run(Script(refund(payment_id="PAY-0000")))
    assert decisions(w, run.trace_id)[-1] == (SERVICE, "DENY", "payment_unknown")
    assert await refunded(w) == 0


@pytest.mark.req("GRT-003")
async def test_a_stricter_service_policy_wins(make: Make) -> None:
    w = await make()  # the gateway allows up to USD 5,000, the service up to USD 2,000
    run = await w.run(Script(refund(240_000), approved_minor=240_000))
    assert decisions(w, run.trace_id)[-1] == (SERVICE, "DENY", "amount_exceeds_policy")
    assert await refunded(w) == 0


# ---- single use ----------------------------------------------------------------------------------


async def together(calls: list[Callable[[], Awaitable[Result]]]) -> list[Result]:
    results: list[Result] = []

    async def one(call: Callable[[], Awaitable[Result]]) -> None:
        results.append(await call())

    async with anyio.create_task_group() as tg:
        for call in calls:
            tg.start_soon(one, call)
    return results


def replica(w: World) -> BillingService:
    """A second billing service process: same database, nothing shared in memory."""
    s = w.service
    from a2agw.store.db import make_engine

    engine = make_engine(s._engine.url.render_as_string(hide_password=False))
    w.engines.append(engine)
    return BillingService(
        engine,
        w.ledger,
        trust=w.trust,
        signer=w.signers[SERVICE],
        policy=s._policy,
        idp=w.idp,
        store=w.store,
        cases=s._cases,
    )


def other_operation(w: World, body: dict[str, Any], operation_id: str) -> dict[str, Any]:
    """The same approval for a new operation ID, with a handoff the gateway could sign."""
    from a2agw.grants.decision import sign_decision
    from a2agw.grants.model import Operation, verify_grants

    operation = replace(Operation.parse(body["operation"]), operation_id=operation_id)
    grant = verify_grants(body["grants"], w.trust)
    handoff = sign_decision(
        w.signers[GATEWAY],
        enforcement_point=GATEWAY,
        decision="ALLOW",
        reason_code="authorized",
        trace_id=body["handoff"]["payload"]["trace_id"],
        chain_root=grant.approval.chain_root,
        caller=REPORTING,
        target=BILLING,
        operation=operation,
        approval=grant.approval,
        grant=grant,
        exp=grant.leaf.exp,
    )
    return {"operation": operation.to_doc(), "grants": body["grants"], "handoff": handoff}


@pytest.mark.req("GRT-003")
@pytest.mark.parametrize("same_operation", [True, False])
async def test_five_parallel_attempts_make_one_refund(make: Make, same_operation: bool) -> None:
    w = await make()
    body = await direct(w)
    services = [w.service, replica(w)]
    bodies = [body if same_operation else other_operation(w, body, f"op_{i}") for i in range(5)]
    results = await together(
        [lambda i=i, b=b: services[i % 2].submit(BILLING, b) for i, b in enumerate(bodies)]
    )
    assert await refunded(w) == 10_000
    assert len(await w.ledger.entries(PAYMENT.payment_id)) == 1
    if same_operation:
        assert {r.outcome for r in results} <= {"executed", "in_progress"}
        receipts = {r.receipt["payload"]["receipt_id"] for r in results if r.receipt}
        assert len(receipts) == 1
    else:
        assert sorted(r.reason_code for r in results) == [
            *["approval_already_used"] * 4,
            "refund_executed",
        ]


@pytest.mark.req("GRT-003")
async def test_a_copy_that_commits_between_two_reads_is_not_a_replay(
    make: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.ext.asyncio import AsyncSession

    w = await make()
    body = await direct(w)
    real, other = AsyncSession.get, replica(w)

    async def get(self: AsyncSession, *args: Any, **kwargs: Any) -> Any:
        found = await real(self, *args, **kwargs)
        monkeypatch.setattr(AsyncSession, "get", real)
        await other.submit(BILLING, body)
        return found

    monkeypatch.setattr(AsyncSession, "get", get)
    late = await w.service.submit(BILLING, body)
    assert (late.decision, late.outcome) == ("ALLOW", "executed")
    assert len(await w.ledger.entries(PAYMENT.payment_id)) == 1


@pytest.mark.req("GRT-003")
async def test_five_parallel_calls_through_the_gateway(make: Make) -> None:
    w = await make()
    body = await direct(w)
    run = w.current.sent[0]
    w.current = Script(refund())
    answers: list[dict[str, Any]] = []

    async def call() -> None:
        answers.append(
            await call_agent(
                lambda: w.client(GATEWAY),
                BILLING,
                w.app_token(REPORTING),
                body["operation"],
                run.grants,
                run.headers,
            )
        )

    async with anyio.create_task_group() as tg:
        for _ in range(5):
            tg.start_soon(call)
    assert len(answers) == 5
    assert await refunded(w) == 10_000
    assert len(await w.ledger.entries(PAYMENT.payment_id)) == 1


@pytest.mark.req("GRT-003")
async def test_a_retry_returns_the_same_receipt(make: Make) -> None:
    w = await make()
    body = await direct(w)
    first = await w.service.submit(BILLING, body)
    again = await replica(w).submit(BILLING, body)
    assert first.receipt is not None and again.receipt == first.receipt
    assert await refunded(w) == 10_000


@pytest.mark.req("GRT-003")
async def test_replay_with_a_new_operation_or_a_new_child_grant(make: Make) -> None:
    w = await make()
    body = await direct(w)
    await w.service.submit(BILLING, body)
    replay = await w.service.submit(BILLING, other_operation(w, body, "op_new"))
    assert (replay.decision, replay.reason_code) == ("DENY", "approval_already_used")
    # A fresh, narrower child of the same approval is still the same approval.
    fresh = narrow(w.signers[REPORTING], body["grants"][:1], delegate=BILLING, limit_minor=10_000)
    replay = await w.service.submit(
        BILLING, other_operation(w, body | {"grants": fresh}, "op_new2")
    )
    assert replay.reason_code == "approval_already_used"
    assert await refunded(w) == 10_000


@pytest.mark.req("GRT-003")
async def test_an_operation_id_cannot_be_reused(make: Make) -> None:
    w = await make()
    await w.run(Script(refund(operation_id="op_fixed")))
    run = await w.run(Script(refund(5_000, operation_id="op_fixed")))
    assert decisions(w, run.trace_id)[-1] == (SERVICE, "DENY", "operation_conflict")
    assert await refunded(w) == 10_000


# ---- receipts and unknown outcomes ------------------------------------------------------------------


@pytest.mark.req("RCP-001")
async def test_a_receipt_can_be_verified_by_anyone(make: Make) -> None:
    w = await make()
    body = await direct(w)
    result = await w.service.submit(BILLING, body)
    receipt = result.receipt
    assert receipt is not None
    operation = refund(**body["operation"])
    entry = await w.ledger.entry(operation.operation_id)
    assert entry is not None

    def check(r: Any, **changes: Any) -> dict[str, bool | None]:
        values: dict[str, Any] = {
            "approval": body["grants"][0],
            "operation": operation,
            "ledger_entry": entry.to_doc(),
            "ledger_checked": True,
        }
        return {c.name: c.ok for c in verify_receipt(r, w.trust, **(values | changes))}

    assert set(check(receipt).values()) == {True}
    p = receipt["payload"]
    assert (p["approved_minor"], p["requested_minor"], p["outcome"]) == (10_000, 10_000, "executed")
    assert PAYMENT.customer_id not in json.dumps(receipt)

    # Forged: changed after signing, or signed by someone who is not the billing service.
    changed = json.loads(json.dumps(receipt))
    changed["payload"]["requested_minor"] = 1
    assert check(changed) == {"signature": False}
    assert check(Signer.generate(SERVICE).sign(receipt["type"], p)) == {"signature": False}
    assert check(w.signers[BILLING].sign(receipt["type"], p)) == {"signature": False}
    # Mismatched: a real receipt with another approval, operation or ledger state.
    other = issue_approval(
        w.signers["approval-issuer"],
        operation,
        approver="alex.finance",
        limit_minor=10_000,
        audience=SERVICE,
        delegate=REPORTING,
        chain_root="r",
        ttl_seconds=60,
    )
    assert check(receipt, approval=other)["approval"] is False
    assert check(receipt, operation=refund(9_000))["operation"] is False
    assert check(receipt, ledger_entry=None)["outcome"] is False
    # Not supplied is "not checked", never "passed".
    alone = {c.name: c.ok for c in verify_receipt(receipt, w.trust)}
    assert alone == {
        "signature": True,
        "format": True,
        "approval": None,
        "operation": None,
        "outcome": None,
    }


@pytest.mark.req("RCP-001")
async def test_no_receipt_without_an_execution(make: Make) -> None:
    w = await make()
    for script in (
        Script(refund(), attempt_minor=100_000),
        Script(refund(), billing_tamper=lambda b: b.update(handoff=None)),
        Script(refund(case_ref=None)),
    ):
        run = await w.run(script)
        assert not [e for e in w.store.read(run.trace_id) if e.event == "receipt.issued"]
    assert await refunded(w) == 0


class LostAnswer(MockLedger):
    """Records the refund, but the answer never arrives."""

    async def refund(self, **kwargs: Any) -> Entry:
        await super().refund(**kwargs)
        raise LedgerTimeout


class LostRequest(MockLedger):
    """The request is still on its way when the caller gives up."""

    late: dict[str, Any]

    async def refund(self, **kwargs: Any) -> Entry:
        self.late = kwargs
        raise LedgerTimeout


@pytest.mark.req("RCP-001")
@pytest.mark.parametrize(
    ("ledger", "outcome", "paid"),
    [(LostAnswer, "executed", 10_000), (LostRequest, "not_executed", 0)],
)
async def test_an_unknown_outcome_is_reconciled_not_repeated(
    make: Make, ledger: type[MockLedger], outcome: str, paid: int
) -> None:
    w = await make(ledger_type=ledger)
    body = await direct(w)
    first = await w.service.submit(BILLING, body)
    assert (first.decision, first.outcome) == ("ALLOW", "unknown")
    retry = await w.service.submit(BILLING, body)
    assert retry.outcome == "unknown"
    replay = await w.service.submit(BILLING, other_operation(w, body, "op_new"))
    assert replay.reason_code == "approval_already_used"
    assert await refunded(w) == paid

    settled = await w.service.reconcile(body["operation"]["operation_id"])
    assert settled.outcome == outcome
    assert settled.receipt is not None and first.receipt is not None
    assert settled.receipt["payload"]["supersedes"] == first.receipt["payload"]["receipt_id"]
    if isinstance(w.ledger, LostRequest):  # now the late request arrives: it finds its key taken
        from refund_demo.ledger import LedgerDeclined

        with pytest.raises(LedgerDeclined):
            await MockLedger.refund(w.ledger, **w.ledger.late)
    assert await refunded(w) == paid


# ---- human review --------------------------------------------------------------------------------------


async def held(w: World, **script: Any) -> tuple[str, str]:
    """A request without its case reference: ``(trace_id, review_id)``."""
    run = await w.run(Script(refund(case_ref=None), **script))
    assert decisions(w, run.trace_id)[-1] == (SERVICE, "PENDING_REVIEW", "evidence_missing")
    assert await refunded(w) == 0
    queue = await w.service.reviews(w.person_token(REVIEWER))
    return run.trace_id, next(r["review_id"] for r in queue if r["trace_id"] == run.trace_id)


def approve(w: World, review_id: str, **kw: Any) -> Awaitable[Result]:
    values: dict[str, Any] = {
        "approve": True,
        "reason": "Return confirmed by the warehouse",
        "evidence_ref": "CASE-501",
    }
    token = kw.pop("token", None) or w.person_token(REVIEWER)
    return w.service.review(token, review_id, **(values | kw))


@pytest.mark.req("REV-001")
async def test_missing_evidence_then_approved(make: Make) -> None:
    w = await make()
    trace_id, review_id = await held(w)
    result = await approve(w, review_id)
    assert (result.decision, result.outcome) == ("ALLOW", "executed")
    assert await refunded(w) == 10_000
    assert result.receipt is not None
    assert result.receipt["payload"]["review_id"] == review_id
    assert result.receipt["payload"]["evidence_ref"] == "CASE-501"
    events = [e for e in w.store.read(trace_id) if e.event.startswith("review.")]
    assert [(e.event, e.actor) for e in events] == [
        ("review.opened", None),
        ("review.approved", "robin.review"),
    ]
    assert await w.service.reviews(w.person_token(REVIEWER)) == []


@pytest.mark.req("REV-001")
async def test_missing_evidence_then_rejected(make: Make) -> None:
    w = await make()
    trace_id, review_id = await held(w)
    result = await approve(w, review_id, approve=False, reason="No return on record")
    assert (result.decision, result.reason_code) == ("DENY", "rejected_by_reviewer")
    with pytest.raises(ReviewRefused, match="review_closed"):
        await approve(w, review_id)
    assert await refunded(w) == 0
    assert "review.rejected" in {e.event for e in w.store.read(trace_id)}


@pytest.mark.req("REV-001")
async def test_who_may_review(make: Make) -> None:
    w = await make()
    _, review_id = await held(w)
    for token in ("", "garbage", w.person_token(APPROVER), w.app_token(BILLING)):
        with pytest.raises(SignInError):
            await approve(w, review_id, token=token or " ")
    with pytest.raises(ReviewRefused, match="reviewer_is_approver"):
        await approve(w, review_id, token=w.person_token(REVIEWER, "alex.finance"))
    with pytest.raises(ReviewRefused, match="reason_required"):
        await approve(w, review_id, reason=" ")
    for evidence in (None, "CASE-000", "CASE-777"):  # none, unknown, about another payment
        with pytest.raises(ReviewRefused, match="evidence_unverified"):
            await approve(w, review_id, evidence_ref=evidence)
    async with w.client(SERVICE) as c:
        assert (await c.get("/reviews")).status_code == 401
        body = {"action": "approve", "reason": "x", "evidence_ref": "CASE-501"}
        assert (await c.post(f"/reviews/{review_id}", json=body)).status_code == 401
    assert await refunded(w) == 0


@pytest.mark.req("REV-001")
async def test_a_hard_denial_never_enters_the_queue(make: Make) -> None:
    w = await make()
    await w.run(Script(refund(case_ref=None), attempt_minor=100_000))
    run = await w.run(Script(refund(case_ref="CASE-777")))  # evidence of another payment
    assert decisions(w, run.trace_id)[-1] == (SERVICE, "DENY", "evidence_mismatch")
    assert await w.service.reviews(w.person_token(REVIEWER)) == []


@pytest.mark.req("REV-001")
async def test_review_cannot_revive_an_expired_approval(
    make: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = await make()
    _, review_id = await held(w)
    token = w.person_token(REVIEWER)
    later = time.time() + 1_000
    # Only the grant checks see the later time; the reviewer's own sign-in stays valid.
    monkeypatch.setattr("a2agw.grants.model.time.time", lambda: later)
    monkeypatch.setattr(
        "refund_demo.identity.jwt.decode",
        lambda *_a, **_k: {"sub": "robin.review", "roles": [REVIEWER]},
    )
    result = await approve(w, review_id, token=token)
    assert (result.decision, result.reason_code) == ("DENY", "approval_expired")
    assert await refunded(w) == 0


@pytest.mark.req("REV-001")
async def test_an_approval_used_while_on_hold(make: Make) -> None:
    w = await make()
    seen: list[dict[str, Any]] = []
    _, review_id = await held(w, billing_tamper=lambda b: seen.append(json.loads(json.dumps(b))))
    used = other_operation(w, seen[0], "op_other")
    used["operation"]["case_ref"] = "CASE-501"
    used = other_operation(w, used, "op_other")
    assert (await w.service.submit(BILLING, used)).outcome == "executed"
    result = await approve(w, review_id)
    assert (result.decision, result.reason_code) == ("DENY", "approval_already_used")
    assert await refunded(w) == 10_000


@pytest.mark.req("REV-001")
async def test_parallel_reviews_make_one_refund(make: Make) -> None:
    w = await make()
    _, review_id = await held(w)
    other = replica(w)
    second = w.person_token(REVIEWER, "kim.review")

    async def review(service: BillingService, token: str) -> Result:
        return await service.review(
            token, review_id, approve=True, reason="ok", evidence_ref="CASE-501"
        )

    results = await together(
        [
            lambda: review(w.service, w.person_token(REVIEWER)),
            lambda: review(other, second),
            lambda: review(w.service, second),
            lambda: review(other, w.person_token(REVIEWER)),
        ]
    )
    assert await refunded(w) == 10_000
    assert len(await w.ledger.entries(PAYMENT.payment_id)) == 1
    assert len({r.receipt["payload"]["receipt_id"] for r in results if r.receipt}) == 1
    assert (await approve(w, review_id)).outcome == "executed"  # a late repeat changes nothing
    assert await refunded(w) == 10_000


@pytest.mark.req("REV-001")
async def test_a_retry_of_a_held_request_stays_on_hold(make: Make) -> None:
    w = await make()
    body = await direct(w, case_ref=None)
    first = await w.service.submit(BILLING, body)
    again = await w.service.submit(BILLING, body)
    assert first.review_id == again.review_id
    assert again.decision == "PENDING_REVIEW"
    assert len(await w.service.reviews(w.person_token(REVIEWER))) == 1


# ---- the evidence holds no secrets -------------------------------------------------------------------------


@pytest.mark.req("IDN-004")
async def test_events_hold_no_tokens_grants_or_customers(make: Make) -> None:
    w = await make()
    held_trace, _ = await held(w)
    scripts = [Script(refund()), Script(refund(), attempt_minor=100_000)]
    traces = [held_trace, *[(await w.run(s)).trace_id for s in scripts]]
    text = json.dumps([e.to_doc() for t in traces for e in w.store.read(t)])
    sent: list[Record] = [g for s in scripts for out in s.sent for g in out.grants or []]
    assert len(sent) == 4
    for secret in (
        PAYMENT.customer_id,
        AUTHORIZATION_KEY,
        "a2agw.approval/1",
        "a2agw.grant/1",
        "Bearer",
        "eyJ",
        "v1.",
        *[g["sig"] for g in sent],
    ):
        assert secret not in text, secret
