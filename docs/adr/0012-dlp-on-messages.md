# ADR 0012: Data loss prevention on message content

Date: 2026-12-22. Status: proposed (accepted when this pull request is merged). Requirements: SEC-005, IDN-004. Ports MCP Gateway's ADR 0014.

## Context

Agents pass free text and files to each other. A credential or a card number in a message reaches every agent on the path, and their logs and models. MCP Gateway already stops these for tool calls; agent calls went through unchecked.

## Decision

1. **Same rules as MCP Gateway**, copied to `src/a2agw/dataplane/dlp.py`: known credential formats, private key blocks, passwords in connection strings, and card numbers that pass the Luhn check. Precision over recall. Names, addresses and other personal data are not detected.
2. **What is scanned.** Text, links, structured data, file names, metadata, artifact names and descriptions, history, and `raw` parts whose media type is text. Not scanned: other binary parts, numbers in structured data, object keys, and protocol fields such as IDs.
3. **Actions.** Request: `block` (default), `log`, `off`. Response: `redact` (default, `[REDACTED:<rule>]`), `block`, `log`, `off`. Deployment defaults come from `A2AGW_DLP_REQUEST_ACTION` and `A2AGW_DLP_RESPONSE_ACTION`. A manifest can set its own, so relaxing an agent is a reviewed pull request:

   ```yaml
   dlp:
     request: log
     response: redact
   ```

4. **Order.** After the ownership check and before the grant check, so the gateway never signs a decision for a call it then blocks. An agent's error text is redacted like a response, also when the response action is `block`.
5. **No values anywhere.** The audit event gets `dlp` with action, count, rule names and places. The caller's error names the rules only. An object key that itself matches a rule is written as `[key]`.
6. **The signed approval records of a protected agent** (ADR 0009) are not scanned. For other agents those metadata keys are scanned like any other.
7. **Cost.** Messages above 32 KiB are scanned in a worker thread. The card matcher was rewritten: the original needed about 14 seconds for a crafted 1 MiB message of single digits, the new one about 4. Both gave the same answer on more than 200,000 random texts.

## Consequences

- This is **on by default**, so the first deployment with it changes behaviour: a caller that sends a card number or token on purpose gets `-32600` until the agent's manifest allows it.
- With `block` on responses, `ListTasks` leaves out a withheld task; `GetTask` on it says why.

## Limitations

- A stream is scanned event by event. A secret split over two artifact chunks is not found.
- It stops accidents, not a sender who wants to hide data: encoding the value is enough to get past it.
