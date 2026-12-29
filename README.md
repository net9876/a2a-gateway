# A2A Gateway

A governed entry point between A2A callers (orchestrators, agents) and a fleet of A2A agents: one place for discovery, caller identity, authorization, task ownership, delegation limits, budgets and audit. It is the A2A counterpart of [MCP Gateway](https://github.com/net9876/mcp-gateway) and uses the same identity, policy and audit patterns.

Status: **M5 (interoperability and hardening) running in an Azure lab** since 2026-12-22. The lab has been on Container Apps since 2026-12-15, with cosign-signed images rolled out by GitHub Actions. It is a lab build, not a production service. The first real agent, a payment-hold analyst that uses tools through MCP Gateway, is live in the lab since 2026-12-22 ([ADR 0007](docs/adr/0007-first-real-agent.md)), next to two echo test agents. Every app there scales to zero, so the first `payment-hold` call after an idle period takes about 3 minutes; warm calls take about 5 seconds. The gateway overhead is measured in CI, not yet in the lab ([load test](docs/load-test.md)). What is live and what is covered by tests only: [project page](https://handsonazure.com/projects/a2a-gateway/). Design: [requirements](docs/requirements.md), [architecture](docs/architecture.md), [implementation brief](docs/implementation-brief.md), [ADRs](docs/adr/). Background: [A2A Gateway: architecture, governance and implementation](https://handsonazure.com/a2a-gateway-architecture-governance-implementation/).

## What works today

- Callers speak **A2A 1.0 or 0.3** over JSON-RPC, or 1.0 over **HTTP+JSON** ([ADR 0010](docs/adr/0010-http-json-binding.md)); agents may offer any of these. Every combination works, streaming included (built on `a2a-sdk` 1.4, ADR 0001).
- Each approved agent appears at `/agents/<alias>` with a gateway Agent Card; the agent's own address is never shown.
- Entra ID bearer tokens (app-only callers and users through a registered host); default-deny allow-list; unknown and forbidden agents look identical (404).
- Agent Cards are **pinned** (SHA-256 of the JCS-canonical card). A changed card makes the agent unavailable until its owner re-pins it. A manifest can also name the owner's public keys (`card_keys`); then an unsigned or wrongly signed card is refused, whatever the pin says ([ADR 0011](docs/adr/0011-card-signatures.md)).
- `GET /agents` lists the agents a caller may use, with description and skills, **without waking any agent**. The verified cards are stored and checked again in the background; a changed card blocks its agent on every replica ([agent cards](docs/agent-cards.md), [ADR 0014](docs/adr/0014-verified-agent-cards.md)). In the lab since 2026-12-27.
- Callers can only see, continue, cancel or subscribe to **their own** tasks and contexts.
- The caller's token is never forwarded; each agent gets only its own credential.
- One JSON audit event per call, without message content or tokens.
- With a database (PostgreSQL, or SQLite locally): shared task ownership and `ListTasks`, a tamper-evident audit hash chain with export, and the **registry in the database**.
- Policy decisions by **OPA** (Rego in `policies/`) or the same rules in process; the gateway fails closed.
- **Approval is a merged pull request** to `registry/`: `a2agw manifest apply` loads it with state-transition checks and records every change with before and after state. A **kill switch** turns an agent or a caller off on every replica; the admin API `/admin/v1` needs the `A2a.Admin` app role (ADR 0002).
- **Delegation chain**: a signed `A2A-Gateway-Chain` header links agent-to-agent calls through the gateway; loops and paths deeper than the limit are refused (ADR 0003).
- **Protected operations**: an agent whose manifest has a `protected` section gets a message only with a signed human approval for exactly that operation; agents can pass on less than they hold, never more ([ADR 0009](docs/adr/0009-human-approval-and-delegated-grants.md)). Shown end to end with mock payments, signed receipts, human review and a trace viewer in the [refund demo](docs/refund-demo.md). Not used in the lab.
- **Traffic control** shared by all replicas: per-caller and per-agent rates and concurrency, a call budget and fan-out limit per delegation root; 429 with `Retry-After` (ADR 0004).
- **Interoperability**: CI runs callers and agents on the JavaScript and Go SDKs through the gateway, over JSON-RPC 1.0 and 0.3 and HTTP+JSON 1.0, with signed cards (`tests/interop`).
- **Data loss prevention**: a message that carries a credential or a card number is refused before it reaches the agent, and matches in responses are redacted; an agent's manifest can set other actions ([ADR 0012](docs/adr/0012-dlp-on-messages.md)).
- **Limits**: 1 MiB requests, a deadline on downstream calls and an idle timeout on streams.
- **OpenTelemetry** spans over OTLP, the caller's trace continued to the agent with `traceparent`, and the trace ID in every audit event (ADR 0005).

## Quick start (offline tests)

```bash
uv sync
uv run pytest
uv run ruff check . && uv run ruff format --check . && uv run pyright
```

## Local demo

Terminal 1 and 2, the fixture agents:

```bash
uv run python examples/echo_agent.py --port 9101
uv run python examples/echo_agent.py --port 9102 --legacy   # A2A 0.3 only
```

Pin their cards (copy each printed `card_sha256` into `registry/agents/<alias>.yaml`):

```bash
uv run a2agw pin echo
uv run a2agw pin echo-legacy
```

Terminal 3, the gateway with the development issuer:

```bash
uv run python scripts/dev_token.py init
export A2AGW_ISSUER=https://dev.a2agw.invalid/v2.0 A2AGW_DEV_JWKS_FILE=.dev/jwks.json
export A2AGW_AUDIENCES='["api://a2agw-dev"]' A2AGW_CALLER_DEMO_ORCHESTRATOR_CLIENT_ID=demo-client
uv run a2agw serve
```

Terminal 4, a caller:

```bash
export A2AGW_DEMO_TOKEN=$(uv run python scripts/dev_token.py token demo-client)
uv run python scripts/demo_client.py echo "hello"                    # a2a-sdk client, 1.0
uv run python scripts/demo_client.py echo-legacy "hello" --raw03     # raw 0.3 request to a 0.3 agent
```

### Chat

Calls for the signed-in user, down to the single payment record: [user identity](docs/user-identity.md), [ADR 0015](docs/adr/0015-user-identity-end-to-end.md). Off by default, not in the lab yet.

One task across several agents, each with less than the one before: [multi-hop](docs/multi-hop.md), [ADR 0016](docs/adr/0016-task-grants-across-agents.md). Off by default.

A chat page whose model finds and chooses the agent through the gateway ([chat orchestrator](docs/chat-orchestrator.md), [ADR 0013](docs/adr/0013-chat-orchestrator.md)). Offline, in one process, with a stand-in for the model (the lab runs it with a real one since 2026-12-27):

```bash
uv run python examples/chat_demo.py    # then open http://localhost:9200
```

## Licence

MIT
