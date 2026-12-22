# ADR 0009: A signed human approval, narrowed on the way, checked where money moves

Date: 2026-12-22. Status: proposed (accepted when this pull request is merged). Requirements: GRT-001, GRT-002, GRT-003, RCP-001, REV-001, TRC-001. Builds on ADR 0003.

## Context

The delegation chain (ADR 0003) says which agents a call passed through and who started it. It does not say that a person agreed to the action, or to how much. A reporting agent that may call a billing agent could ask it to refund any amount, and a root ID in the chain proves nothing about consent.

We want: a person approves one refund of up to USD 100; the approval travels through several agents; no agent can raise it, move it to another payment or use it twice; and afterwards an auditor can see what happened without believing any agent.

## Decision

### 1. Consent is a separate signed record

The chain keeps its meaning (who called whom) and ordinary calls do not change. Business authorization is a list of signed records:

- **Approval** (`a2agw.approval/1`), signed by an *approval issuer* after it authenticated the person. It binds a single-use ID, the approver, action, payment, customer, amount limit in minor units, currency, reason, audience (the executing service), the first delegate, the number of allowed redelegations, the **chain root**, issue time and expiry.
- **Child grant** (`a2agw.grant/1`), signed by the agent that holds the parent. It names the parent's digest and the next delegate, and can only lower the limit, shorten the expiry and use up a redelegation. It has no field for payment, customer or currency; a grant that carries one is refused.

The effective right is the approval, narrowed by every child, narrowed by the local policy of whoever checks. The delegates of the grants must be the end of the signed chain path, and the approval's root must be the chain's root. An approval copied into a fresh chain therefore fails.

Records are canonical JSON with an Ed25519 signature, integers only. They are not JWTs, so nobody can mistake them for access tokens.

### 2. Grants travel in message metadata

The caller puts the operation and the grants into the A2A message metadata (`a2agw.authorization/v1`). The gateway replaces `a2agw.handoff/v1` there with its own signed decision. No new header is sent downstream, so the rule "the only gateway header is `A2A-Gateway-Chain`" still holds. Message *parts* are still never an authorization input (AUZ-004).

### 3. The gateway checks before each protected handoff

An agent is protected by a section in its manifest, approved like everything else in `registry/`:

```yaml
protected:
  action: refund.create
  audience: mock-billing
  max_amount_minor: 500000
  currencies: [USD]
```

A message to such an agent needs valid grants for exactly the requested operation. The gateway signs an ALLOW or DENY decision for each one. A refusal is `authorization_denied: <reason code>`, is audited, and does not reach the agent. Without `A2AGW_GRANT_TRUST_FILE` and `A2AGW_DECISION_KEY_FILE` every call to a protected agent is refused.

### 4. The service that moves money checks again and owns single use

The billing service does not trust the agent that calls it, and it does not trust the gateway alone. It verifies approval, grants, the gateway's decision, its own policy and the payment on record.

It then stores the **original approval's ID** under a primary key, in the transaction that claims the operation and before it calls the ledger. Child grants, retries, parallel requests, replicas and reviews all meet at that row. A retry of the same operation returns the stored result. The gateway deliberately keeps no use counter: two counters could disagree.

### 5. Allowed is not executed

Only the billing service issues an execution receipt (`a2agw.receipt/1`), signed and holding the ledger entry. A request stopped earlier has the signed decision of the component that stopped it, and no receipt. If the ledger does not answer, the outcome is `unknown` and the approval stays used. Reconciliation asks the ledger and first blocks a late arrival; it never executes a refund.

### 6. A person can supply evidence, not override a refusal

| Situation | Result |
| --- | --- |
| Forged, replayed, expired, mismatched or over a limit | DENY, final, never in the review queue |
| No approval, or no gateway decision | DENY |
| Everything valid, supporting case missing or not verifiable | PENDING_REVIEW, nothing executed |
| Supporting case belongs to another payment | DENY |

A reviewer signs in, must not be the approver, and gives a reason and the evidence. All checks then run again, so a review cannot revive an expired or used approval.

## Trust boundaries

| Component | Signs | Is trusted for | Is not trusted for |
| --- | --- | --- | --- |
| Approval issuer | Approvals | That this person approved this | Executing anything |
| Agents | Child grants | Passing on less than they hold | Amounts, outcomes, identities |
| Gateway | Decisions | That the call came through this chain | That money moved |
| Billing service | Decisions, receipts | What it executed | Who approved |
| Ledger | nothing | Whether an entry exists | |

Each verifier has a trust file with public keys *per role*: an agent's key cannot sign an approval, and a gateway's key cannot sign a receipt.

**Issuance.** The issuer takes the approver from its own sign-in, never from the request, and refuses people without the approver role. A root ID or a caller-supplied name is never consent. The issuer in this repository is a test issuer with keys made for each run. A real one needs a screen that shows the person exactly what they sign, and a protected key.

## Enforcing it for MCP tools

The same rule applies when the refund is an MCP tool instead of an A2A agent: the check belongs in front of the tool and in the tool's server, not in the agent's prompt.

1. The agent sends the operation and the grants in the `_meta` field of `tools/call`, not in the tool arguments, so the model neither sees nor writes them.
2. The MCP gateway treats the tool as protected, compares the **real tool arguments** with the approved operation and checks the grants as in decision 3.
3. The tool server verifies again and consumes the approval as in decision 4. A tool server that cannot do this must not offer the tool.

This is a design only. MCP Gateway is not changed here.

## Consequences

- Other agents and callers see no difference; agents without a `protected` section never reach the new code.
- The core (`src/a2agw/grants/`) knows amounts, payments and customers. A second kind of protected action with other fields needs a new operation type.
- Every component needs a clock that is right within 30 seconds, and new keys mean new trust files.

## Limitations

- Mock payments only. Issuer, billing service, reviewer sign-in, ledger and viewer are demo code in `examples/refund_demo/`, not products.
- The keys are files. There is no rotation, revocation list or key vault. An approval that was issued by mistake can only expire.
- The caller chooses the trace ID (W3C). Two requests can share one; the viewer warns when that happens. Trace IDs are for finding evidence and are never used for authorization.
- The demo's event store is not tamper-evident. The decisions and receipts in it are signed, the other events are not. The gateway's own audit log has the hash chain (AUD-002).
- The viewer shows missing events as unknown, but it cannot detect that an unsigned event was removed if nothing else refers to it.
- Someone who holds the billing service's key can sign a false receipt. That is why the receipt is compared with the ledger.
