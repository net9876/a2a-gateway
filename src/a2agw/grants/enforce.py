"""The gateway's check before a call reaches a protected agent (GRT-002).

An agent is protected when its manifest has a ``protected`` section. Every message to it must
then carry one operation and the grants for it. Calls to other agents are not touched.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, cast

from a2a.types import Message
from google.protobuf.json_format import MessageToDict

from a2agw.audit.events import canonical_json
from a2agw.dataplane.delegation import Chain
from a2agw.grants.decision import AUTHORIZATION_KEY, HANDOFF_KEY, Outcome, sign_decision
from a2agw.grants.model import (
    Approval,
    Denied,
    Effective,
    LocalPolicy,
    Operation,
    authorize,
    verify_grants,
)
from a2agw.grants.signed import Record, RecordError, Signer, Trust, strict_loads
from a2agw.registry.manifests import AgentManifest

ENFORCEMENT_POINT = "a2a-gateway"


@dataclass(frozen=True, slots=True)
class DecisionView:
    """What the audit event records about the check."""

    reason_code: str
    record: Record | None
    operation: Operation | None = None
    approval: Approval | None = None
    grant: Effective | None = None


class GrantRefused(Exception):
    def __init__(self, view: DecisionView) -> None:
        super().__init__(view.reason_code)
        self.view = view

    @property
    def code(self) -> str:
        return self.view.reason_code


def _authorization(message: Message) -> tuple[Any, Any]:
    raw = MessageToDict(message.metadata).get(AUTHORIZATION_KEY)
    if raw is None:
        raise Denied("authorization_missing")
    try:
        doc = strict_loads(raw) if isinstance(raw, str) else None
    except RecordError:
        doc = None
    if not isinstance(doc, dict) or not set(cast(dict[str, Any], doc)) <= {"operation", "grants"}:
        raise Denied("authorization_malformed")
    d = cast(dict[str, Any], doc)
    return d.get("operation"), d.get("grants")


@dataclass(frozen=True, slots=True)
class GrantEnforcer:
    trust: Trust
    signer: Signer

    def check(
        self, message: Message, manifest: AgentManifest, chain: Chain, trace_id: str | None
    ) -> DecisionView:
        """Verify, then put the gateway's handoff in ``message``; or :class:`GrantRefused`."""
        rule = manifest.protected
        assert rule is not None
        policy = LocalPolicy(rule.action, rule.audience, rule.max_amount_minor, rule.currencies)
        operation: Operation | None = None
        grant: Effective | None = None
        passed: list[str] = []

        def record(decision: Outcome, code: str, approval: Approval | None) -> Record:
            return sign_decision(
                self.signer,
                enforcement_point=ENFORCEMENT_POINT,
                decision=decision,
                reason_code=code,
                trace_id=trace_id,
                chain_root=chain.root,
                caller=chain.path[-2] if chain.depth > 1 else None,
                target=manifest.alias,
                operation=operation,
                approval=approval,
                grant=grant,
                exp=min(chain.expires, grant.leaf.exp) if grant and decision == "ALLOW" else None,
                passed=passed,
            )

        try:
            op_doc, grants = _authorization(message)
            operation = Operation.parse(op_doc)
            grant = verify_grants(grants, self.trust)
            passed.append("signatures and expiry")
            # The approval names the chain it was given for. A caller that drops its chain gets
            # a new root here and fails, so a fresh root is no way around the approval.
            if grant.approval.chain_root != chain.root:
                raise Denied("chain_root_mismatch", grant.approval)
            passed.append("request chain")
            # Every delegate must be the agent that really is at that place on the signed path.
            if len(grant.hops) < 2 or chain.path[-len(grant.hops) :] != grant.delegates:
                raise Denied("holder_mismatch", grant.approval)
            passed.append("authorized agents")
            authorize(operation, grant, policy, passed)
        except Denied as e:
            signed = record("DENY", e.code, e.approval)
            raise GrantRefused(DecisionView(e.code, signed, operation, e.approval, grant)) from None
        allowed = record("ALLOW", "authorized", grant.approval)
        message.metadata[HANDOFF_KEY] = canonical_json(allowed)
        return DecisionView("authorized", allowed, operation, grant.approval, grant)


def unavailable() -> GrantRefused:
    """A protected agent, but no trusted keys: fail closed (nothing can be signed either)."""
    return GrantRefused(DecisionView("verification_unavailable", None))
