# Chat orchestrator

A chat page in front of the gateway. The user asks in plain words; the orchestrator asks the
gateway which agents it may call, lets a model choose one, sends the task over A2A and shows the
answer with its evidence. Decisions and limits: [ADR 0013](adr/0013-chat-orchestrator.md).

Status: in the Azure lab since 2026-12-27. Checked there with a real model and Entra sign-in: steps
1, 3, 4, 7 and 8 of the smoke test below. The first answer from idle took 178 seconds, a warm one
under 6. Steps 2, 5, 6 and 9 have not been run in Azure.

## One question

```mermaid
sequenceDiagram
    actor User
    participant Chat as Chat page and orchestrator
    participant Entra
    participant Model
    participant GW as A2A Gateway
    participant Agent as payment-hold
    participant Tools as MCP Gateway

    User->>Chat: sign in
    Chat->>Entra: code + PKCE, managed identity as client assertion
    Entra-->>Chat: who the user is (kept in the server)
    User->>Chat: Why is PAY-1042 on hold?
    Chat->>Entra: token of the managed identity
    Chat->>GW: GET /agents
    GW-->>Chat: agents this caller may call, with skills
    Chat->>Model: conversation + agents as functions
    Model-->>Chat: delegate(payment-hold, task)
    Note over Chat: alias in the list? numbers from the conversation?
    Chat->>GW: SendMessage (returnImmediately, traceparent)
    GW->>Agent: the gateway's own credential and chain
    Agent->>Tools: payment, then policy
    loop until the task stops, 210 s at most
        Chat->>GW: GetTask
    end
    GW-->>Chat: explanation + evidence
    Chat-->>User: answer, evidence, trace ID
```

When the agent asks something back (`input-required`), the next message continues the same task
and context, unless the user changed the subject.

| Module | What it does |
| --- | --- |
| `server` | Page, JSON API, cookies, limits, settings (listed at the top of the file) |
| `sign_in`, `sessions` | Entra sign-in; sessions and their chats, in memory |
| `dialogue` | One turn: discover, choose, send, wait; what a retry may do |
| `planner` | The model's functions and the checks on its choice |
| `catalog`, `gateway` | The agent list as data; A2A calls and what each error means |
| `tracing` | Trace ID per turn; spans over OTLP when configured |

## Run it locally

Everything in one process, without Azure, sign-in or cost. A word counter stands in for the model:

```bash
uv run python examples/chat_demo.py            # http://localhost:9200
uv run python examples/chat_demo.py --slow 6   # to see the progress
```

Try "Why is PAY-1042 on hold?", then "Why is my payment on hold?" and answer its question. With
`MODEL_ENDPOINT` and `MODEL_DEPLOYMENT` set and after `az login`, the demo uses that model instead;
this costs tokens.

Tests: `uv run pytest tests/test_chat_orchestrator.py`.

## Deploy to the lab

Needs the owner's approval first: a public address, a new Entra app and paid model tokens. The
person who runs it needs the same rights as for the lab so far, plus the right to consent to
`openid` and `profile` for the tenant (Terraform does it).

1. In `infra/terraform/envs/minibank-lab/terraform.tfvars` set `chat_enabled = true`. To let others
   in, add their object IDs to `chat_user_object_ids`. `allowed_ip_ranges` applies to the chat too.
2. Run `./scripts/lab-deploy.ps1` and read the plan. New: the identity, role assignments, the sign-in
   app `a2agw-chat-lab`, the container app `a2agw-chat`. Changed: the gateway's environment (the new
   caller's client ID) and the deploy identity's rights. Nothing may be destroyed.
3. Set the repository variable `LAB_CHAT` to `true`, then run the `deploy-lab` workflow on `main`. It
   rolls out the signed chat image, and the gateway image whose registry contains the new caller.
   Until then the page opens, but the gateway refuses the chat ("could not sign in").

To switch it off: `./scripts/lab-deploy.ps1` with `chat_enabled = false`, and `LAB_CHAT` removed. To
stop its calls at once: `a2agw suspend caller lab-chat-orchestrator --reason "…"`.

## Smoke test in Azure

Start with every app idle for 10 minutes. Write down the trace IDs.

| # | Do | Expect |
| --- | --- | --- |
| 1 | Open `terraform output chat_url` in a private window, sign in | The page with your name |
| 2 | Sign in as a user who is not assigned | Entra refuses |
| 3 | Ask "Why is PAY-1042 on hold?" | Progress, then the reason with evidence `MB-BEN-001`; up to about 4 minutes cold, seconds warm |
| 4 | New chat: "Why is my payment on hold?", then "PAY-1042" | A question, then the answer |
| 5 | Ask "What is the weather in Oslo?" | No suitable agent; no agent call in the audit |
| 6 | `a2agw suspend agent payment-hold --reason test`, ask again, then reinstate | No agent is available; after reinstating it answers, without a redeploy |
| 7 | `curl -i <chat_url>/api/chats` without a cookie | 401 |
| 8 | Find the trace ID of step 3 in the gateway's audit and in the chat's log | Caller `lab-chat-orchestrator`, one `SendMessage`; no message text, no user name |
| 9 | Wait until idle | `a2agw-chat` back at zero replicas |

If the chat answers "could not sign in to the A2A Gateway": the app role is minutes old, or the
gateway does not know the caller yet (step 3 of the deployment).
