"""Reason codes and what they mean in plain language (one vocabulary for every component)."""

from __future__ import annotations

REASONS: dict[str, str] = {
    "authorized": "The request matches a valid human approval and every limit on the way.",
    # the authorization itself
    "authorization_missing": "No signed human approval came with the request.",
    "authorization_malformed": "The authorization data could not be read.",
    "operation_malformed": "The requested operation could not be read.",
    "approval_untrusted": "The approval was not signed by a trusted approval issuer.",
    "approval_forged": "The approval's signature is not valid: it was forged or changed.",
    "approval_expired": "The approval has expired.",
    "approval_not_yet_valid": "The approval is not valid yet.",
    "grant_forged": "A delegated grant's signature is not valid, or its signer is not trusted.",
    "grant_unlinked": "A delegated grant does not belong to the approval it came with.",
    "grant_scope_change": "A delegated grant tried to change what was approved.",
    "grant_widened": "A delegated grant tried to allow more, or for longer, than its parent.",
    "grant_expired": "The delegated grant has expired.",
    "redelegation_not_allowed": "An agent passed the approval on without permission to do so.",
    "holder_mismatch": "The agent presenting the approval is not the one it was given to.",
    "chain_root_mismatch": "The approval belongs to a different request chain.",
    # the operation against the authorization
    "action_mismatch": "The approval is for a different action.",
    "audience_mismatch": "The approval is meant for a different service.",
    "payment_mismatch": "The approval is for a different payment.",
    "customer_mismatch": "The approval is for a different customer.",
    "currency_mismatch": "The approval is in a different currency.",
    "reason_mismatch": "The approval was given for a different reason.",
    "amount_exceeds_grant": "The requested amount is higher than the approved limit.",
    "amount_exceeds_policy": "The requested amount is higher than local policy allows.",
    "currency_not_allowed": "Local policy does not allow this currency.",
    # the gateway
    "verification_unavailable": "The gateway is not set up to check approvals, so it refused.",
    "handoff_missing": "The request did not come through the gateway's check.",
    "handoff_invalid": "The gateway's signed decision is not valid or has expired.",
    "handoff_mismatch": "The gateway's signed decision is for a different request.",
    # the billing service
    "approval_already_used": "This approval was already used. An approval works once.",
    "operation_conflict": "This operation ID was already used for a different request.",
    "payment_unknown": "The original payment does not exist.",
    "evidence_missing": "Supporting evidence is missing. A person must review the request.",
    "evidence_unverified": "The supporting evidence could not be verified. A person must review.",
    "evidence_mismatch": "The supporting evidence belongs to a different payment.",
    "rejected_by_reviewer": "A reviewer rejected the request.",
    # execution
    "refund_executed": "The refund is recorded in the ledger.",
    "refund_declined": "The ledger declined the refund. No refund was recorded.",
    "outcome_unknown": "The ledger did not confirm the result. It must be reconciled.",
    "reconciled_not_executed": "Reconciliation confirmed that no refund was recorded.",
}


def explain(code: str) -> str:
    return REASONS.get(code, "No explanation is recorded for this reason code.")
