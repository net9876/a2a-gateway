# A2A Gateway

A governed entry point between A2A callers (orchestrators, agents) and a fleet of A2A agents: one place for discovery, caller identity, authorization, task ownership, audit and, later, delegation limits and budgets. It is the A2A counterpart of [MCP Gateway](https://github.com/net9876/mcp-gateway) and uses the same identity, policy and audit patterns.

Status: **M2 governance done locally** (M2a–M2e); next is M3 (delegation, budgets, OpenTelemetry). Not deployed anywhere. Design: [requirements](docs/requirements.md), [architecture](docs/architecture.md), [implementation brief](docs/implementation-brief.md), [ADRs](docs/adr/). Background: [A2A Gateway: architecture, governance and implementation](https://handsonazure.com/a2a-gateway-architecture-governance-implementation/).

## What works today

- Callers speak **A2A 1.0 or 0.3** (JSON-RPC); agents may offer either. Every combination works, streaming included (built on `a2a-sdk` 1.4, ADR 0001).
- Each approved agent appears at `/agents/<alias>` with a gateway Agent Card; the agent's own address is never shown.
- Entra ID bearer tokens (app-only callers and users through a registered host); default-deny allow-list; unknown and forbidden agents look identical (404).
- Agent Cards are **pinned** (SHA-256 of the JCS-canonical card). A changed card makes the agent unavailable until its owner re-pins it.
- Callers can only see, continue, cancel or subscribe to **their own** tasks and contexts.
- The caller's token is never forwarded; each agent gets only its own credential.
- One JSON audit event per call, without message content or tokens.
- With a database (PostgreSQL, or SQLite locally): shared task ownership and `ListTasks`, a tamper-evident audit hash chain with export, and the **registry in the database**.
- Policy decisions by **OPA** (Rego in `policies/`) or the same rules in process; the gateway fails closed.
- **Approval is a merged pull request** to `registry/`: `a2agw manifest apply` loads it with state-transition checks and records every change with before and after state. A **kill switch** turns an agent or a caller off on every replica; the admin API `/admin/v1` needs the `A2a.Admin` app role (ADR 0002).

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

## Licence

MIT
