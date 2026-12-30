# CLAUDE.md

A2A Gateway: a governed entry point between A2A callers and many A2A agents. Python, built on `a2a-sdk` (ADR 0001). Design docs: `docs/requirements.md` (requirement IDs), `docs/architecture.md`; the task list is `docs/implementation-brief.md`. Sibling project: `C:\projects\mcp-gateway` (reuse its patterns; copied code names its origin).

## Commands

```bash
uv sync
uv run pytest                      # offline: gateway + fixture agents over ASGI
uv run ruff check . && uv run ruff format --check . && uv run pyright
uv run a2agw validate              # registry manifests
uv run modelgw validate --registry deploy/lab/model-registry   # model registry (ADR 0019)
uv run modelgw serve --port 8090                                # the Model Gateway (docs/model-gateway.md)
uv run modelgw db upgrade && uv run modelgw manifest apply      # its database (MODELGW_DATABASE_URL)
uv run a2agw pin <alias>           # fetch a card, print its pin (owner approves changes)
uv run a2agw serve                 # see README "Local demo" for the dev issuer settings
# With A2AGW_DATABASE_URL (postgresql+asyncpg://… or sqlite+aiosqlite:///./dev.db):
uv run a2agw db upgrade            # migrations
uv run a2agw tasks prune --days 30 # ownership retention; also expired admission budgets/leases
uv run a2agw audit verify          # recompute the audit hash chain (AUD-002)
uv run a2agw manifest apply [--dry-run]   # load registry/ into the database (REG-007)
uv run a2agw cards status|check [--all]|show <alias>   # verified cards, background checks (docs/agent-cards.md)
uv run a2agw suspend agent|caller <name> --reason "…"   # kill switch; reinstate <id>, suspensions, changes
uv run a2agw audit export --to ./audit-export && uv run a2agw audit verify-export ./audit-export
MSYS_NO_PATHCONV=1 docker run --rm -v "$PWD/policies:/p" openpolicyagent/opa:1.23.2 test /p -v   # Rego tests
A2AGW_TEST_OPA_URL=http://localhost:8181 uv run pytest tests/test_policy.py   # parity with a running OPA
uv run python scripts/e2e_user_identity.py --mcp-gateway ../mcp-gateway   # user identity through both gateways (docs/user-identity.md)
uv run python scripts/e2e_multi_hop.py --mcp-gateway ../mcp-gateway   # one task across three agents (docs/multi-hop.md)
uv run a2agw grants show|revoke <id>   # one task's grant tree
uv run python scripts/evaluate_routing.py [--check]   # routing strategies on labelled cases, simulated (evals/minibank)
uv run python scripts/e2e_model_gateway.py --mcp-gateway ../mcp-gateway   # Model Gateway between agents and models, stand-in models
terraform -chdir=infra/terraform/envs/minibank-lab test   # offline, mock providers (after init -backend=false in a copy without state)
uv run python scripts/load_test.py   # gateway overhead, about a minute (docs/load-test.md)
PYTHONPATH=agents AGENT_STATE_URL=… uv run python -m agent_state.migrate   # tables for saved chats (docs/context.md)
uv run python scripts/compare_context.py   # model requests before and after the Context Builder, no cost (docs/context.md)
A2AGW_TEST_INTEROP=js,go uv run pytest tests/interop   # other SDKs; set-up in test_interop.py
A2AGW_TEST_DATABASE_URL=postgresql+asyncpg://… uv run pytest tests/test_store.py tests/test_registry_db.py tests/test_agent_cards.py tests/test_task_grants.py   # SQL tests on PostgreSQL
A2AGW_TEST_MODEL_GATEWAY=1 uv run pytest tests/test_payment_hold_agent.py tests/test_chat_orchestrator.py   # agents' tests through the Model Gateway
```

## Layout

`src/a2agw/`: `admin/` (admin API), `store/` (database, migrations, registry apply and kill switch), `dataplane/` (routes, routing `RequestHandler`, downstream clients and card cache, background card checks, delegation chain, admission, tracing), `telemetry.py` (OTLP export), `identity/` (Entra tokens, on-behalf-of and signed limits), `policy/` (allow-list; OPA in M2), `tasks/` (ownership store), `grants/` (signed approvals and grants, ADR 0009), `taskgrants/` (task policies and the grant tree, ADR 0016), `registry/` (manifests, card pin and rewrite), `audit/`. Manifests in `registry/`, fixture agent in `examples/`. `src/modelgw/`: the Model Gateway, a second service (ADR 0018 to 0020, `docs/model-gateway.md`); `a2agw` never imports it, and it imports only the `a2agw` modules listed in `tests/test_model_registry.py`. Its manifests are in `model-registry/` (made-up samples) and `deploy/lab/model-registry/`. `agents/payment_hold/`: the first real agent (ADR 0007), its own image and dependency group; it must not import `a2agw`; `specialist.py` there runs the three multi-hop agents. `agents/chat_orchestrator/`: chat page and orchestrator, a caller of the gateway under the same rules (ADR 0013, `docs/chat-orchestrator.md`). `agents/agent_context/`: what a model gets to see, by policy file (ADR 0017); every model call goes through it, and it imports neither `a2agw` nor a client. `agents/agent_models/`: where model calls go, a model endpoint or the Model Gateway (`MODEL_GATEWAY_URL`), never both. `examples/refund_demo/`: mock-payment demo with receipts, review and trace viewer (`docs/refund-demo.md`); its tests put `examples/` on the path.

## Rules (do not relax without the owner)

- Never forward the caller's token or cookies downstream (IDN-003, SEC-001). No tokens or message content in logs, audit or errors (IDN-004).
- Default deny. Unknown, not approved and forbidden agents all answer 404; foreign tasks/contexts answer TaskNotFound (AUZ-001, TSK-002/003).
- Downstream URLs come only from manifests, never from cards (SEC-002).
- The gateway sends three headers of its own downstream, all signed: `A2A-Gateway-Chain` (DLG-001, ADR 0003) and, to agents with credential `obo` only, `A2A-Gateway-Delegation` with a token exchanged for the user (IDN-006, ADR 0015). If the exchange fails the call fails, never app-only; a caller's chain is accepted only from the caller whose manifest `agent:` is its holder. The third, `A2A-Gateway-Grant` (AUZ-006, ADR 0016), goes only to agents with `requires_grant`: grants only shrink, the database decides, no database means no call, and an agent calling for a user starts nothing.
- A task policy (`registry/tasks/`) changes only with a new `version`. Text and model output never grant anything (AUZ-004).
- Nothing deployment-specific in `src/`; the repo is publish-safe at every commit (no secrets, GUIDs, emails, internal hostnames). CI runs gitleaks with a GUID rule.
- Small PRs, one milestone task each, requirement IDs in the PR body, tests marked `@pytest.mark.req("ID")`. Never push to `main` directly. Conventional commit prefixes.
- No Azure resources until the owner approves M4.
