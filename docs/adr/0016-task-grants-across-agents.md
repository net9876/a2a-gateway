# ADR 0016: One task across several agents, under a grant that only shrinks

Date: 2026-12-29. Status: proposed (accepted when this pull request is merged). Requirements: IDN-003, IDN-006, IDN-007, AUZ-001, AUZ-004, AUZ-005, AUZ-006, TSK-002, DLG-001, DLG-003, AUD-001. Extends ADR 0003 and ADR 0015. Counterpart: MCP Gateway ADR 0019.

## Context

ADR 0015 carries a signed-in user through one agent. As soon as that agent asks another one, three questions have no answer: did the user ask for this at all, how much of it may the next agent do, and who stops a chain that has gone wrong? A user's token cannot answer them. It says who the user is, not what they asked for, and it is as good for a release as for a question.

## Decision

```mermaid
sequenceDiagram
    autonumber
    participant C as Chat
    participant G as A2A Gateway
    participant L as payment-lead
    participant F as fraud-check
    participant K as compliance-check
    participant M as MCP Gateway
    participant R as MiniBank servers
    C->>G: POST /v1/task-requests: task, resource, the user's own words
    Note over G: policy, user role, words name this payment only<br/>root grant stored
    G-->>C: root grant (audience: this gateway, holder: chat)
    C->>G: message to payment-lead + root grant
    Note over G: path, permissions, budget.<br/>Two new grants, tokens exchanged for the user
    G->>L: user token for L + chain + grant for calling on + limits for its tool
    L->>M: own exchanged token + limits
    M->>G: POST /v1/grants/authorize: still valid? count this call
    G-->>M: yes
    M->>R: token for the user; the record's own access list decides
    L->>G: message to fraud-check + chain + its grant (own exchanged token)
    G->>F: the same again, with less
    F->>G: message to compliance-check
    G->>K: the same again, with less
    K-->>F: policy
    F-->>L: risk and policy
    L-->>C: payment, risk and policy
```

1. **A task policy is a reviewed file.** `registry/tasks/<task>.yaml` names who may start the task, the kind of resource, business permissions and the user role each needs, the allowed paths, per agent the tools with their arguments, and a budget. What is not written does not exist. A change needs a new version, and ends every grant made under the old one.
2. **A task starts with a request, not with a model.** The chat's model proposes a task and a resource. The gateway decides on the user's token and on **the words the user wrote**, which the chat sends along. The words must name exactly that one resource and none of the policy's conflicting words (release, refund, …). Otherwise the answer is `clarification_required` and the user is asked. Text can only stop a request here; it never grants anything (AUZ-004). The gateway keeps a hash of the request, not the text.
3. **Protected tasks are refused** until there is a verified source of approvals: `approval: required` always answers `approval_required`. `release-payment` is written down so that this is visible and tested. Payment approvals of ADR 0009 are a separate mechanism and do not open it.
4. **Two grants for each hop, for two audiences.** `A2A-Gateway-Grant` lets the agent call on through this gateway. The limits in `A2A-Gateway-Delegation` let it use its tools at the MCP Gateway and now also carry the arguments. Neither works in place of the other. Both name one holder, and the holder must match the caller's own exchanged token.
5. **Permissions only shrink.** Each hop gets: what the parent holds ∩ what the policy allows on this path ∩ what the user's roles allow now ∩ what the caller asked to hand on (`A2A-Gateway-Permissions`, optional). Tools come from the policy for the agent, not from the parent, so agents with entirely different tools can work on one task. An agent already on the path does not exist for its successors.
6. **An agent that calls for a user starts nothing.** Its caller manifest has `agent:` and `on_behalf_of: true`. Every request needs the grant and the chain it was given: calls, follow-ups, listing and cards. Without them there is no fallback to the agent itself.
7. **The database is the authority; tokens only point into it.** Migration `0007` stores the tree: root, grants, tool calls, spending. Issuing, spending and revoking lock the root's row, so parallel branches and replicas share one budget. Nothing is cached. No database means no call.
8. **The MCP Gateway asks before every tool call**, as itself, with the role `A2a.Grants`, which opens nothing else. So a revoked task, a changed policy, a suspended agent or an empty budget stops tools as soon as it stops messages.
9. **Retries are recognised.** The same message ID with the same content is the same hop: same grant, nothing spent, three times at most. The same ID with other content is refused. Tool calls work alike.

### What stays as it was

Agents without `requires_grant` do not see any of this. `payment-hold-user` (one hop) and the machine-only path keep their manifests, headers and tests. An agent with `requires_grant` cannot be reached without a grant by anyone.

## Alternatives

- **Self-contained tokens that agents narrow themselves** (macaroons, biscuits). No question back to the gateway, but no immediate revocation and no shared budget either, and those were required.
- **Let the MCP Gateway read the grant tables.** One network call less. Two services would then share a schema, and the MCP Gateway would need access to this database.
- **Entra roles for each task.** Entra cannot express "this payment, once, for the next ten minutes".
- **Let a model judge whether the request fits.** It would turn text into permission. A word list is crude, but it fails towards asking.

## Limits

- **The words come from the chat application.** A compromised chat could invent them. It would still be held to tasks it may start, to the user's roles and to the record's own access list. Only one application may start tasks.
- **The word list is English and literal.** "Do not release it" is asked back too. An unlisted synonym passes, and then starts a task that can only read.
- **A chain of exchanges.** At the third agent the user's token has been exchanged five times on the way, and once more for its tool. Guidance is to stay at two or three. Whether the lab tenant accepts this is **not proven until the Azure run**; `docs/multi-hop.md` keeps the result.
- **Agents that wait hold their caller.** Cold starts add up, so the deadlines are 150, 330 and 510 seconds inside a grant of 600.
- **An agent can still misuse what it has.** It may repeat its one read or answer wrongly. The budget and the arguments bound the damage; they do not make the answer true.
- **Losing the database stops every task**, by design.
