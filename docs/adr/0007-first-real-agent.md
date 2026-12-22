# ADR 0007: First real agent, the payment-hold analyst

- Status: accepted
- Date: 2026-12-19
- Requirements: Q-02, IDN-003, IDN-004, REG-003, NFR-SEC-001

## Context

The lab ran only echo fixtures (ADR 0006). Q-02 asked which real agent comes first. MiniBank's
Foundry agents run from a local script and do not speak A2A. MCP Gateway already serves two
approved, read-only MiniBank tools: payment status and hold policy.

## Decision

Owner decision (2026-12-19): a new agent, **`payment-hold`**, that explains why a payment is on
hold and what the policy requires. A call crosses both gateways:
caller → A2A Gateway → agent → MCP Gateway → tools.

- **Lives in this repository** (`agents/payment_hold`) as its own image. Its packages are a
  separate dependency group; the gateway image does not get them, and it imports nothing from
  `a2agw`.
- **Own managed identity, no secrets to other services.** It signs in to the model
  (`Cognitive Services OpenAI User` on one account) and to MCP Gateway (app role plus two
  grants, kept in MCP Gateway's repository). The caller's token never reaches it.
- **The gateway presents a credential** (`bearer_env`, Key Vault secret `payment-hold-token`).
  The fixtures accept anyone in the shared environment; this agent costs money per call, so it
  refuses everyone else. Only its card is public.
- **Code limits the model.** The payment must be named by the user; the first step is always
  the lookup; only that payment and only the policy for its reason code can be read; at most
  five model calls and 150 seconds, below the lab gateway's 180 (see Update). No write tool
  exists.
- **Two artifacts:** `explanation` (model text) and `evidence` (status, reason, policy ID and
  version, taken from the tool results, so it can be checked without trusting the model).
- Without exactly one payment ID the task waits in `input-required`; failures end in `failed`
  with a message that names no internals.

## Consequences

- Tasks are in memory and the app scales to zero: a task waiting for input is lost when the
  agent stops. One replica at most. A shared task store is needed before that changes.
- A card change needs a new pin. `deploy-lab` updates the agent first, then the gateway; between
  the two the agent is unavailable (pin mismatch), which is the intended failure.
- The gateway's credential is static; rotation means a new secret value and a restart of both
  apps.
- MCP Gateway sees the agent, not the original caller. Acting for a user would need
  on-behalf-of in both gateways.
- Cost: model tokens per call and some active seconds; nothing while idle.

## Update 2026-12-22: time limits cover a cold start

The first live calls failed: every app in the path scales to zero, and the agent gave up on MCP
Gateway after 30 seconds while it needed about 50 to start. Warm, the same call takes 5 seconds.
Measured from zero: A2A Gateway about 50 s, agent 25 s, MCP Gateway 49 s, first tool listing
28 s (it asks every registered server and waits for the slowest).

The limits now nest with room for that: one MCP Gateway reply 100 s, the agent 150 s, the lab
gateway's downstream call 180 s (`A2AGW_REQUEST_TIMEOUT_SECONDS`; the default stays 60), all
below the 240 s limit of Container Apps ingress. Apps still scale to zero, so the first call
after an idle period is slow but should finish. The alternative, one replica of each gateway
always running, costs money while idle and does not remove the agent's and tool servers' starts.

Verified in the lab on 2026-12-22 after the rollout: two calls with every app at zero succeeded in
179 and 177 seconds; the gateway waited 100 and 106 seconds for the agent. The tightest limit left
is MCP Gateway's 30 seconds per tool server: its slowest cold steps took 25 to 26.
