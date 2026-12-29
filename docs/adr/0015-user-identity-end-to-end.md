# ADR 0015: The signed-in user's identity reaches the payment record

Date: 2026-12-27. Status: proposed (accepted when this pull request is merged). Requirements: IDN-002, IDN-003, IDN-006, AUZ-001, TSK-002, DLG-001. Answers [Q-01]. Extends ADR 0013. Counterpart: MCP Gateway ADR 0018.

## Context

The lab chat signs a user in, but every later call goes out as the application. No service behind the chat can tell two users apart, so a payment cannot be shared with one and hidden from the other. The final decision must be made where the record is, on an identity that service can check itself.

## Decision

```mermaid
sequenceDiagram
    autonumber
    participant U as User
    participant C as Chat (sign-in app)
    participant G as A2A Gateway
    participant E as Entra ID
    participant P as payment-hold-user
    participant M as MCP Gateway
    participant R as minibank-payments
    U->>C: sign in, ask
    Note over C: token T1: aud = A2A Gateway, azp = chat.<br/>Stays in the server-side session
    C->>G: T1
    Note over G: caller allowed AND user role allowed
    G->>E: exchange T1 (own managed identity)
    E-->>G: T2: aud = agent, azp = A2A Gateway
    G->>P: T2 + signed limits (user, actor, tools, expiry)
    P->>E: exchange T2
    E-->>P: T3: aud = MCP Gateway, azp = agent
    P->>M: T3 + the same signed limits
    Note over M: limits match T3, tool within limits,<br/>agent grant AND user role
    M->>E: exchange T3
    E-->>M: T4: aud = payments, azp = MCP Gateway
    M->>R: T4
    Note over R: checks T4 itself, then:<br/>is this record shared with tid/oid?
```

1. **Each hop gets its own token.** A service exchanges the token it received for one with the next service as audience (Entra on-behalf-of). No token is forwarded. Each receiver checks signature, issuer, audience, expiry, tenant, scope and the acting application (`azp`). Services prove themselves with their managed identity, which their app registration trusts; there is no client secret.
2. **A new kind of principal, `agent_for_user`.** A caller manifest with `on_behalf_of: true` is accepted only with a user token, and other callers only without one. Access needs the caller in `allowed_callers` **and** the user's role in `user_roles`. Roles never replace the caller, nor the caller the roles.
3. **Limits travel as a signed assertion**, `A2A-Gateway-Delegation`: an Ed25519 JWT with tenant, user, acting agent, original caller, chain ID and allowed tools. The tools are the agent's rule narrowed by the caller's. It lasts ten minutes at most, and never longer than the user's token or the delegation chain. MCP Gateway holds only the public key, and accepts the assertion only beside a token of the same tenant, user and agent. The agent can pass it on, not change it.
4. **No downgrade.** An agent with `credential: obo` refuses app-only callers. If an exchange fails, the call fails (503 `user_token_unavailable`) and the agent is not called. When the feature is on, the chat's managed identity loses its role at the gateway, so it cannot fall back to itself.
5. **The user agent is a deployment of its own**, `payment-hold-user`: same image, its own identity, no static secret. The machine-only path (`payment-hold`, `minibank-mcp-l2`) stays as it was, with separate callers and grants.
6. **Isolation is by tenant, user and client.** That is the owner of tasks and contexts at the gateway. The agent's task store is separated by user again. Exchanged tokens are cached by tenant, user, client and scope, for an hour at most and never past the expiry of the token they came from.
7. **Audit** gains the principal kind and tenant. The chain ID joins the events of both gateways, and the W3C trace ID joins all services. Tokens, assertions and payment contents are never written.

This adds one signed header and one exchanged token to what the gateway sends downstream. `CLAUDE.md` names both. The rule that the caller's own token is never forwarded is unchanged.

## Alternatives

- **Send the user's ID in a header or in the message.** Any service in the path, or the model, could write another one.
- **Only the gateway's signed assertion, no Entra tokens.** Fewer exchanges, but the payment server would have to trust this gateway instead of the identity provider.
- **Put the limits in Entra roles only.** Entra cannot express "this caller, for this call, only these tools".

## Limits

- **Three exchanges in a row.** Community guidance is to keep on-behalf-of chains to two or three. If a Conditional Access policy asks for a new sign-in step at a later hop, the call fails; the claims challenge is not passed back to the browser.
- **Not proven in Entra yet.** All checks so far ran locally with a stand-in for Entra. Managed identity as the federated credential of an on-behalf-of client follows Microsoft's documentation and must be confirmed in the lab.
- **A role that is removed keeps working until the tokens expire**, about an hour. The kill switch works at once.
- **The machine-only server still holds the same synthetic payments**, without a user check, inside the private environment. Real data must not be served on both paths.
- **No agent-to-agent hop on behalf of a user yet** (added by ADR 0016, under a task grant). A caller that is itself an agent cannot have `on_behalf_of`, and a `protected` agent cannot use `obo`. Both are refused when the manifest is loaded.
- A chat session ends with the user's token (about an hour), and the user signs in again. No refresh token is kept.
