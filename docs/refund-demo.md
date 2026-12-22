# Refund demo: approval, block, receipt, review

A local run of [ADR 0009](adr/0009-human-approval-and-delegated-grants.md): a person approves a refund of USD 100, and an agent then asks for USD 1,000. **All payments are mock.** The ledger is a local SQLite file, every key is made for the run, and nothing leaves the computer.

```
refund desk → gateway → reporting agent → gateway → billing agent → billing service → ledger
                             │                │                          │
                       asks a person     checks approval,          checks everything
                       to approve        grants and chain          again, uses the
                                                                   approval once
```

## Run it

```bash
uv sync
uv run python examples/refund_demo/demo.py --screenshot
```

The gateway, both agents, the billing service and the viewer start on free localhost ports and talk over HTTP. The demo runs each scenario, compares the viewer's verdict and the **change in the ledger** with the expected result, prints one line per scenario and exits with 1 if one differs. It writes to `refund-demo-out/`:

| File | Content |
| --- | --- |
| `blocked.json`, `allowed.json`, `reviewed.json`, `contradicted.json` | One trace each: the viewer's answer and the sanitized events |
| `receipt.json`, `ledger-entry.json`, `trust.json` | The receipt of the allowed run, the ledger entry, the public keys |
| `blocked-refund.png` | The blocked run as the viewer served it |

`--screenshot` needs Chrome or Edge; set `CHROME` if it is not found. To use the viewer yourself:

```bash
uv run python examples/refund_demo/demo.py --serve
```

Open the printed address, enter the printed access code and paste one of the printed trace IDs. The viewer is read-only, needs the auditor role and has no list of traces.

## What the scenarios show

| Scenario | Stopped by | Ledger |
| --- | --- | --- |
| USD 100 approved, USD 100 requested | nobody | +100 |
| USD 100 approved, USD 1,000 requested | gateway, `amount_exceeds_grant` | no change |
| Narrowed to USD 60: USD 60, then USD 61 | second one: gateway | +60, no change |
| Missing, forged or expired approval | gateway | no change |
| Other payment, customer, currency or reason | gateway | no change |
| Approval moved to a fresh request chain | gateway, `chain_root_mismatch` | no change |
| Five parallel attempts | billing service: one execution | +100 once |
| Case reference missing, reviewer approves | held first | +100 after the review |
| Case reference missing, reviewer rejects | reviewer | no change |
| Agent claims a refund it never submitted | the viewer shows the contradiction | no change |

Requests that a dishonest billing agent changes *after* the gateway's check, replays, two service replicas, lost ledger answers and parallel reviews are covered by the tests:

```bash
uv run pytest tests/test_grants.py tests/test_refund_demo.py tests/test_trace_viewer.py
```

## Verify a receipt yourself

The check needs only public keys. With the published samples:

```bash
PYTHONPATH=examples uv run python -m refund_demo.receipts docs/samples/refund-demo/receipt.json \
  --trust docs/samples/refund-demo/trust.json \
  --ledger-entry docs/samples/refund-demo/ledger-entry.json
```

In PowerShell set `$env:PYTHONPATH = "examples"` first. A check without its input is reported as *not checked*, never as passed. The binding to the original approval needs the approval itself, which the samples leave out on purpose; the tests cover it.

## How to read the viewer

- **Denied** is a decision, not a payment outcome. *Payment outcome* is what the ledger answered when the page was opened.
- **Reached** means the component, or one behind it, recorded the call. **Not reached** needs a verified denial that explains it. Everything else is **unknown**.
- Each decision and receipt is verified again when the page is opened. One that fails is not used, and a warning says so.

## The samples

[`samples/refund-demo/`](samples/refund-demo/) holds the output of one real local run. The events contain names of test people, references and amounts. They contain no token, no approval or grant, no message text and no customer ID. A test verifies the signatures of the samples on every run. Limitations: see the ADR.
