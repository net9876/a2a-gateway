"""Transaction Trace Viewer: evidence, unknowns, isolation, access (TRC-001)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from a2a.utils.errors import InternalError
from refund_demo.agents import Script
from refund_demo.identity import AUDITOR, REVIEWER
from refund_demo.trace import BILLING, GATEWAY, SERVICE, TraceEvent, TraceStore, from_audit
from refund_demo.view import build_view
from refund_demo.world import PAYMENT, World, build, refund

from a2agw.audit.events import AuditEvent, Decision
from a2agw.grants.decision import DECISION

pytestmark = pytest.mark.req("TRC-001")

SAMPLES = Path(__file__).resolve().parents[1] / "docs" / "samples" / "refund-demo"


@pytest.fixture
async def world(tmp_path: Path) -> AsyncIterator[World]:
    w = await build(tmp_path)
    yield w
    await w.aclose()


async def view(w: World, trace_id: str) -> dict[str, Any]:
    v = await build_view(trace_id, w.store.read(trace_id), w.trust, w.ledger)
    assert v is not None
    return v


def states(v: dict[str, Any]) -> list[str]:
    return [h["state"] for h in v["hops"]]


async def test_blocked_refund(world: World) -> None:
    run = await world.run(Script(refund(), attempt_minor=100_000))
    v = await view(world, run.trace_id)
    assert (v["verdict"]["status"], v["verdict"]["by"]) == ("DENIED", GATEWAY)
    assert v["verdict"]["reason"] == "The requested amount is higher than the approved limit."
    assert (v["approved_minor"], v["requested_minor"], v["currency"]) == (10_000, 100_000, "USD")
    assert (v["initiator"]["name"], v["approver"]["name"]) == ("refund-desk", "alex.finance")
    assert states(v) == ["reached", "reached", "not_reached", "not_reached", "not_reached"]
    assert (v["money"]["state"], v["money"]["refunded_minor"]) == ("none", 0)
    assert v["receipt"] is None and v["warnings"] == []
    denied = v["timeline"][-1]
    assert (denied["decision"], denied["signature"]) == ("DENY", "verified")
    assert "customer" in denied["checks_passed"]
    assert "approved amount" not in denied["checks_passed"]


async def test_allowed_refund(world: World) -> None:
    run = await world.run(Script(refund(), narrow_to=10_000))
    v = await view(world, run.trace_id)
    assert (v["verdict"]["status"], v["verdict"]["by"]) == ("ALLOWED", SERVICE)
    assert states(v) == ["reached"] * 5
    assert (v["money"]["state"], v["money"]["amount_minor"]) == ("refunded", 10_000)
    assert v["receipt"]["outcome"] == "executed"
    assert all(c["ok"] for c in v["receipt"]["checks"])
    times = [e["time"] for e in v["timeline"]]
    assert times == sorted(times)


async def test_review_history(world: World) -> None:
    run = await world.run(Script(refund(case_ref=None)))
    v = await view(world, run.trace_id)
    assert (v["verdict"]["status"], v["money"]["state"]) == ("ON HOLD", "none")
    token = world.person_token(REVIEWER)
    review_id = (await world.service.reviews(token))[0]["review_id"]
    await world.service.review(
        token, review_id, approve=True, reason="<b>checked</b>", evidence_ref="CASE-501"
    )
    v = await view(world, run.trace_id)
    assert (v["verdict"]["status"], v["money"]["state"]) == ("ALLOWED", "refunded")
    assert [(r["event"], r["reviewer"]) for r in v["reviews"]] == [
        ("review.opened", None),
        ("review.approved", "robin.review"),
    ]
    html = await page(world, run.trace_id)
    assert "&lt;b&gt;checked&lt;/b&gt;" in html and "<b>checked</b>" not in html


async def test_an_agent_that_claims_success_is_contradicted(world: World) -> None:
    run = await world.run(Script(refund(), billing_lies=True))
    v = await view(world, run.trace_id)
    assert v["money"]["state"] == "none"
    assert v["verdict"]["status"] == "UNKNOWN"  # no decision of the service was recorded
    assert v["hops"][3]["state"] == "unknown"
    assert "the ledger does not confirm it" in " ".join(v["warnings"])


async def test_a_denial_says_nothing_about_money(world: World) -> None:
    run = await world.run(Script(refund(), attempt_minor=100_000))
    events = world.store.read(run.trace_id)
    v = await build_view(run.trace_id, events, world.trust, None)
    assert v is not None
    assert (v["verdict"]["status"], v["money"]["state"]) == ("DENIED", "unknown")
    assert v["hops"][4]["state"] == "unknown"


@pytest.mark.parametrize(
    ("missing", "field"),
    [("approval-issuer", "approver"), (GATEWAY, "initiator")],
)
async def test_missing_events_are_unknown(world: World, missing: str, field: str) -> None:
    run = await world.run(Script(refund(), attempt_minor=100_000))
    events = [e for e in world.store.read(run.trace_id) if e.component != missing]
    v = await build_view(run.trace_id, events, world.trust, world.ledger)
    assert v is not None
    assert v[field]["name"] == "unknown"
    if missing == GATEWAY:
        # Without the signed denial there is no verdict and no reason to say "not reached".
        assert v["verdict"]["status"] == "UNKNOWN"
        assert states(v) == ["unknown", "reached", "unknown", "unknown", "unknown"]
        assert v["approved_minor"] is None


async def test_a_changed_decision_is_not_used(world: World) -> None:
    run = await world.run(Script(refund(), attempt_minor=100_000))
    events = world.store.read(run.trace_id)
    denial = events[-1]
    assert denial.record is not None
    payload = denial.record["payload"] | {"decision": "ALLOW"}
    events[-1] = replace(denial, decision="ALLOW", record=denial.record | {"payload": payload})
    v = await build_view(run.trace_id, events, world.trust, world.ledger)
    assert v is not None
    assert v["verdict"]["status"] == "UNKNOWN"
    assert any("failed verification" in w for w in v["warnings"])


async def failed_call(w: World) -> str:
    """The gateway allows the call, then the billing agent fails: here, as when a tool it needs
    is denied to it."""

    def fail(body: dict[str, Any]) -> None:
        raise InternalError(message="The tool was denied")

    return (await w.run(Script(refund(), billing_tamper=fail))).trace_id


async def test_a_call_that_fails_after_it_was_allowed(world: World) -> None:
    trace_id = await failed_call(world)
    event = world.store.read(trace_id)
    failed = next(e for e in event if e.event == "call.failed" and e.target == BILLING)
    assert (failed.decision, failed.reason_code, failed.outcome) == (
        "ALLOW",
        "authorized",
        "InternalError",
    )
    v = await view(world, trace_id)
    assert v["warnings"] == []
    assert (v["verdict"]["status"], v["money"]["state"]) == ("UNKNOWN", "none")
    assert "the call to the billing agent did not complete" in v["verdict"]["reason"]
    row = next(r for r in v["timeline"] if r["event_id"] == failed.event_id)
    assert (row["decision"], row["signature"]) == ("ALLOW", "verified")
    assert row["text"] == (
        "Checked the approval and allowed the call to Billing agent, which did not complete"
    )
    assert v["approved_minor"] == 10_000
    assert states(v)[2] == "reached"


async def test_a_changed_decision_of_a_failed_call_is_not_used(world: World) -> None:
    trace_id = await failed_call(world)
    events = world.store.read(trace_id)
    i, failed = next((i, e) for i, e in enumerate(events) if e.record is not None)
    assert failed.record is not None
    payload = failed.record["payload"] | {"decision": "DENY"}
    events[i] = replace(failed, decision="DENY", record=failed.record | {"payload": payload})
    v = await build_view(trace_id, events, world.trust, world.ledger)
    assert v is not None
    assert any("failed verification" in w for w in v["warnings"])
    assert v["approved_minor"] is None


@pytest.mark.parametrize(
    ("audited", "outcome", "signed", "expected"),
    [
        ("allow", "ok", True, ("call.allowed", "ALLOW")),
        ("deny", "authorization_denied", True, ("call.denied", "DENY")),
        # The response was withheld: the call had been allowed, and the agent did run.
        ("deny", "dlp_blocked", True, ("call.failed", "ALLOW")),
        ("error", "downstream_timeout", True, ("call.failed", "ALLOW")),
        # Without a signed decision, a failure is not a denial.
        ("error", "downstream_unavailable", False, ("call.failed", None)),
        ("deny", "task_not_found", False, ("call.denied", "DENY")),
    ],
)
def test_an_audit_event_keeps_its_authorization_decision(
    audited: Decision, outcome: str, signed: bool, expected: tuple[str, str | None]
) -> None:
    event = from_audit(
        AuditEvent(
            event="a2a.call",
            decision=audited,
            outcome=outcome,
            trace_id="a" * 32,
            signed_decision={"type": DECISION} if signed else None,
        )
    )
    assert event is not None
    assert (event.event, event.decision) == expected


async def test_a_record_of_another_trace_is_not_used(world: World) -> None:
    one = await world.run(Script(refund(), attempt_minor=100_000))
    two = await world.run(Script(refund(), attempt_minor=50_000))
    moved = replace(world.store.read(one.trace_id)[-1], trace_id=two.trace_id)
    events = [*world.store.read(two.trace_id)[:-1], moved]
    v = await build_view(two.trace_id, events, world.trust, world.ledger)
    assert v is not None and v["verdict"]["status"] == "UNKNOWN"


async def test_traces_are_isolated(world: World) -> None:
    blocked = await world.run(Script(refund(), attempt_minor=100_000))
    allowed = await world.run(Script(refund()))
    v = await view(world, blocked.trace_id)
    # The other trace refunded the same payment. This request still has no refund.
    assert (v["money"]["state"], v["money"]["refunded_minor"]) == ("none", 10_000)
    assert v["verdict"]["status"] == "DENIED"
    html = await page(world, blocked.trace_id)
    other = await view(world, allowed.trace_id)
    for value in (allowed.trace_id, other["ids"]["approval_id"], other["ids"]["operation_id"]):
        assert value not in html


# ---- HTTP ----------------------------------------------------------------------------------


async def page(w: World, trace_id: str) -> str:
    async with w.client("viewer") as c:
        response = await c.get(
            f"/traces/{trace_id}",
            headers={"Authorization": f"Bearer {w.person_token(AUDITOR)}"},
        )
    assert response.status_code == 200
    return response.text


async def test_access_control(world: World) -> None:
    run = await world.run(Script(refund(), attempt_minor=100_000))
    path = f"/traces/{run.trace_id}"
    async with world.client("viewer") as c:
        assert (await c.get(path)).status_code == 303
        assert (await c.get(path + ".json")).status_code == 401
        for token in ("x", world.person_token(REVIEWER), world.app_token(BILLING)):
            headers = {"Authorization": f"Bearer {token}"}
            assert (await c.get(path + ".json", headers=headers)).status_code == 401
        auditor = {"Authorization": f"Bearer {world.person_token(AUDITOR)}"}
        response = await c.get(path + ".json", headers=auditor)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert (await c.get("/traces/" + "0" * 32, headers=auditor)).status_code == 404
        assert (await c.get("/traces/nope", headers=auditor)).status_code == 404
        for method in ("POST", "PUT", "DELETE"):  # read-only
            assert (await c.request(method, path, headers=auditor)).status_code == 405


async def test_sign_in_form(world: World) -> None:
    run = await world.run(Script(refund()))
    code = world.apps["viewer"].state.access_code
    async with world.client("viewer") as c:
        assert (await c.post("/login", content="code=wrong")).status_code == 401
        response = await c.post("/login", content=f"code={code}")
        assert response.status_code == 303
        assert "HttpOnly" in response.headers["set-cookie"]
        response = await c.get(f"/?trace={run.trace_id}")
        assert response.headers["location"] == f"/traces/{run.trace_id}"
        assert (await c.get(response.headers["location"])).status_code == 200


async def test_the_page_shows_no_sensitive_data(world: World) -> None:
    run = await world.run(Script(refund(), attempt_minor=100_000))
    html = await page(world, run.trace_id)
    for text in ("DENIED", "USD 100.00", "USD 1,000.00", "No refund recorded", "Not reached"):
        assert text in html
    assert "DEMO: mock payments, no real money" in html
    grants = run.script.sent[0].grants or []
    for secret in (PAYMENT.customer_id, "eyJ", *[g["sig"] for g in grants]):
        assert secret not in html


# ---- the shared contract -----------------------------------------------------------------------


def test_the_event_contract_is_closed(tmp_path: Path) -> None:
    good = TraceEvent(trace_id="a" * 32, component=GATEWAY, event="call.allowed")
    store = TraceStore(tmp_path / "t.db")
    store.add(good)
    assert store.read("a" * 32) == [good]
    assert store.read("b" * 32) == []
    with pytest.raises(ValueError, match="trace-event"):
        TraceEvent.from_doc(good.to_doc() | {"token": "x"})
    with pytest.raises(ValueError, match="32 lower-case"):
        TraceEvent(trace_id="nope", component=GATEWAY, event="x")
    with pytest.raises(ValueError, match="signed decisions and receipts"):
        replace(good, record={"type": "a2agw.approval/1"})


@pytest.mark.parametrize(
    ("name", "status", "last"),
    [("blocked", "DENIED", "not_reached"), ("allowed", "ALLOWED", "reached")],
)
async def test_the_published_samples_still_verify(name: str, status: str, last: str) -> None:
    """The samples in docs/ are real runs: their signatures check with the sample keys."""
    from a2agw.grants.signed import Trust

    doc = json.loads((SAMPLES / f"{name}.json").read_text(encoding="utf-8"))
    trust = Trust.from_file(SAMPLES / "trust.json")
    events = [TraceEvent.from_doc(e) for e in doc["events"]]
    v = await build_view(events[0].trace_id, events, trust, None)
    assert v is not None
    assert v["verdict"]["status"] == status == doc["view"]["verdict"]["status"]
    assert doc["view"]["hops"][4]["state"] == last
    assert v["money"]["state"] == "unknown"  # the ledger is not part of the sample
