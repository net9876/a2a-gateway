"""Secrets and card numbers in message content (SEC-005).

Credential-shaped values are assembled at run time, so no literal token sits in the
repository for secret scanners to trip on.
"""

from __future__ import annotations

import json
import time
from dataclasses import replace
from typing import Any

import pytest
from a2a.types import Message, Part, SendMessageRequest, Task
from google.protobuf.json_format import MessageToDict, ParseDict

from a2agw.dataplane import dlp
from a2agw.registry.manifests import ManifestError, parse_agent
from tests.conftest import agent_doc, msg_v03, msg_v10

pytestmark = pytest.mark.req("SEC-005")

# Test card number published by the network (Luhn-valid, not a real account).
VISA = "4111 1111 1111 1111"
SECRETS = {
    "github_token": "ghp_" + "Ab1" * 12,
    "aws_access_key_id": "AKIA" + "Q7" * 8,
    "private_key": "{0}BEGIN RSA PRIVATE KEY{0}\nMIIEow\n{0}END RSA PRIVATE KEY{0}".format("-" * 5),
    "jwt": "eyJhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiIxMjM0In0" + "." + "s" * 43,
    "slack_token": "xoxb-" + "1234567890-abcdef",
    "google_api_key": "AIza" + "x" * 35,
    "stripe_secret_key": "sk_" + "live_" + "a1" * 12,
    "anthropic_api_key": "sk-" + "ant-" + "api03-" + "z" * 30,
    "openai_api_key": "sk-" + "proj-" + "y" * 30,
    "grafana_token": "glc" + "_" + "Z" * 40,
    "azure_storage_key": "AccountKey=" + "k" * 86 + "==",
    "azure_sas_signature": "https://a.blob.core.windows.net/c?sv=1&sig=" + "S" * 44,
    "connection_string_password": "Server=db;Password=" + "hunter2x" + ";",
}
LOG_REQUEST = {"dlp_request_action": "log"}


def _request(*parts: Any, **fields: Any) -> SendMessageRequest:
    return ParseDict({"message": {"parts": list(parts)}, **fields}, SendMessageRequest())


# --- rules -------------------------------------------------------------------------------


def test_every_rule_has_a_sample() -> None:
    assert set(SECRETS) | {"pan"} == dlp.RULE_IDS


@pytest.mark.parametrize("rule", sorted(SECRETS))
def test_secret_rules(rule: str) -> None:
    assert dlp.scan_request(_request({"text": f"before {SECRETS[rule]} after"})).rules == [rule]


@pytest.mark.parametrize(
    ("text", "found"),
    [
        (VISA, True),
        ("378282246310005", True),
        ("card:4111111111111111.", True),
        (f"{VISA} 0423", True),
        ("4111 1111 1111 1112", False),  # Luhn fails
        ("1234567812345670", False),  # no card network starts with 1
        ("id 41111111111111111111111", False),  # part of a longer number
        ("order 2026-12-13 total 1234", False),
    ],
)
def test_card_numbers(text: str, found: bool) -> None:
    assert bool(dlp.scan_request(_request({"text": text})).count) is found


def test_every_content_field_is_scanned_and_values_stay_out_of_the_report() -> None:
    raw = __import__("base64").b64encode(VISA.encode()).decode()
    task = ParseDict(
        {
            "id": "4111111111111111",  # an ID is not content
            "status": {"message": {"parts": [{"text": VISA}]}},
            "artifacts": [
                {
                    "artifactId": "a",
                    "name": VISA,
                    "description": VISA,
                    "metadata": {"m": VISA},
                    "parts": [
                        {"data": {"data": {"list": ["ok", VISA]}}},
                        {"url": f"https://x.test/?pwd={SECRETS['jwt']}"},
                        {"raw": raw, "mediaType": "text/csv", "filename": f"{VISA}.csv"},
                        {"raw": raw, "mediaType": "image/png"},
                        {"text": "x", "metadata": {VISA: VISA}},
                    ],
                }
            ],
            "history": [{"parts": [{"text": VISA}], "metadata": {"a/b": VISA}}],
            "metadata": {"t": VISA},
        },
        Task(),
    )
    before = task.SerializeToString()
    found = dlp.scan_response(task, redact=False)
    assert task.SerializeToString() == before
    assert sorted(f.path for f in found.findings) == [
        "/artifacts/0/description",
        "/artifacts/0/metadata/m",
        "/artifacts/0/name",
        "/artifacts/0/parts/0/data/data/list/1",
        "/artifacts/0/parts/1/url",
        "/artifacts/0/parts/2/filename",
        "/artifacts/0/parts/2/raw",
        "/artifacts/0/parts/4/metadata/[key]",
        "/history/0/metadata/a~1b",
        "/history/0/parts/0/text",
        "/metadata/t",
        "/status/message/parts/0/text",
    ]
    assert VISA not in json.dumps(found.report("log"))

    assert dlp.scan_response(task, redact=True).count == found.count
    doc = MessageToDict(task)
    assert doc["id"] == "4111111111111111"
    assert doc["artifacts"][0]["parts"][0]["data"]["data"]["list"] == ["ok", "[REDACTED:pan]"]
    assert task.artifacts[0].parts[2].raw == b"[REDACTED:pan]"
    assert dlp.scan_response(task, redact=False).count == 0


def test_digits_of_other_scripts() -> None:
    """Arabic-Indic and full-width digits are read as digits: no crash, and no way around."""

    def rules(text: str) -> list[str]:
        request = SendMessageRequest(message=Message(parts=[Part(text=text)]))
        return dlp.scan_request(request).rules

    assert rules("\u0664" * 16 + ", " + "\u0967 " * 20) == []
    for zero in (0x0660, 0xFF10):
        assert rules("".join(chr(zero + int(ch)) for ch in "4111111111111111")) == ["pan"]


async def test_long_number_in_other_digits_reaches_the_agent(harness: Any) -> None:
    h = await harness()
    body = await h.rpc("echo", "SendMessage", msg_v10("\u0664" * 16))
    assert "result" in body


def test_scan_time_is_linear() -> None:
    """The worst texts found, at 128 KiB: well under a second each. A rule that backtracks
    or a quadratic matcher would take minutes."""
    marker = "{0}BEGIN PRIVATE KEY{0}".format("-" * 5)
    for unit in ("4 ", "3 8 ", "4", "eyJ", "xoxb-", "Password=", marker):
        text = unit * (128 * 1024 // len(unit))
        started = time.process_time()
        dlp.scan_request(SendMessageRequest(message=Message(parts=[Part(text=text)])))
        assert time.process_time() - started < 5, unit


# --- gateway -----------------------------------------------------------------------------


@pytest.mark.parametrize("version", ["1.0", "0.3"])
async def test_request_is_blocked_before_the_agent(harness: Any, version: str) -> None:
    h = await harness()
    await h.rpc("echo", "SendMessage", msg_v10("warm up"))
    calls = len(h.agents["echo"].requests)
    if version == "1.0":
        body = await h.rpc("echo", "SendMessage", msg_v10(f"pay with {VISA}"))
        events = await h.stream("echo", "SendStreamingMessage", msg_v10(f"pay with {VISA}"))
    else:
        body = await h.rpc("echo", "message/send", msg_v03(f"pay with {VISA}"), version=None)
        events = await h.stream("echo", "message/stream", msg_v03(f"pay {VISA}"), version=None)
    for answer in (body, events[0]):
        assert answer["error"]["code"] == -32600 and "(pan)" in answer["error"]["message"]
    assert len(h.agents["echo"].requests) == calls

    event = h.audit.events[-1]
    assert (event.decision, event.outcome, event.policy_id) == (
        "deny",
        "dlp_blocked",
        "a2agw.dlp_request",
    )
    assert event.dlp["request"] == {
        "action": "block",
        "count": 1,
        "rules": ["pan"],
        "findings": [{"rule": "pan", "path": "/message/parts/0/text"}],
    }
    assert VISA not in "".join(e.to_json() for e in h.audit.events)


async def test_response_is_redacted_everywhere(harness: Any) -> None:
    h = await harness(settings_extra=LOG_REQUEST)
    text = f"card {VISA} end"
    sent = await h.rpc("echo", "SendMessage", msg_v10(text))
    task = sent["result"]["task"]
    assert task["artifacts"][0]["parts"][0]["text"] == "echo: card [REDACTED:pan] end"
    got = await h.rpc("echo", "GetTask", {"id": task["id"]})
    listed = await h.rpc("echo", "ListTasks", {"includeArtifacts": True})
    streamed = await h.stream("echo", "SendStreamingMessage", msg_v10(text))
    held = await h.rpc("echo", "SendMessage", msg_v10(f"hold {VISA}"))
    canceled = await h.rpc("echo", "CancelTask", {"id": held["result"]["task"]["id"]})
    for answer in (sent, got, listed, streamed, held, canceled):
        assert VISA not in json.dumps(answer) and "[REDACTED:pan]" in json.dumps(answer)
    sent_event = next(e for e in h.audit.events if e.method == "SendMessage")
    assert sent_event.dlp["request"]["action"] == "log"
    assert sent_event.dlp["response"]["action"] == "redact"
    assert sent_event.outcome == "ok"


async def test_response_can_be_withheld(harness: Any) -> None:
    h = await harness(settings_extra={**LOG_REQUEST, "dlp_response_action": "block"})
    clean = await h.rpc("echo", "SendMessage", msg_v10("clean"))
    body = await h.rpc("echo", "SendMessage", msg_v10(VISA))
    assert "withheld" in body["error"]["message"] and VISA not in json.dumps(body)
    assert h.audit.events[-1].policy_id == "a2agw.dlp_response"
    events = await h.stream("echo", "SendStreamingMessage", msg_v10(VISA))
    assert "withheld" in json.dumps(events[-1]) and VISA not in json.dumps(events)
    # A withheld task does not hide the others.
    listed = await h.rpc("echo", "ListTasks", {})
    assert [t["id"] for t in listed["result"]["tasks"]] == [clean["result"]["task"]["id"]]


async def test_large_messages_are_scanned_too(harness: Any) -> None:
    """Off the event loop above SCAN_INLINE_BYTES; the result is the same."""
    h = await harness()
    filler = "lorem ipsum " * 5000
    body = await h.rpc("echo", "SendMessage", msg_v10(filler + VISA))
    assert "(pan)" in body["error"]["message"]
    h = await harness(settings_extra=LOG_REQUEST)
    body = await h.rpc("echo", "SendMessage", msg_v10(filler + VISA))
    text = body["result"]["task"]["artifacts"][0]["parts"][0]["text"]
    assert text.endswith("[REDACTED:pan]")


async def test_off_and_per_agent_actions(harness: Any) -> None:
    h = await harness()
    gateway = h.app.state.gateway
    echo = replace(h.registry.agents["echo"], dlp_request="off", dlp_response="off")
    await gateway.replace_registry(replace(h.registry, agents={**h.registry.agents, "echo": echo}))
    body = await h.rpc("echo", "SendMessage", msg_v10(VISA))
    assert body["result"]["task"]["artifacts"][0]["parts"][0]["text"] == f"echo: {VISA}"
    assert h.audit.events[-1].dlp is None
    other = await h.rpc("legacy", "SendMessage", msg_v10(VISA))  # still the default
    assert "error" in other


async def test_agent_errors_are_redacted(harness: Any) -> None:
    def failing(alias: str, app: Any) -> Any:
        async def wrapped(scope: Any, receive: Any, send: Any) -> None:
            if scope["type"] != "http" or scope["method"] != "POST":
                await app(scope, receive, send)
                return
            request = json.loads((await receive())["body"])
            error = {"code": -32004, "message": f"no: {VISA}"}
            body = json.dumps({"jsonrpc": "2.0", "id": request["id"], "error": error}).encode()
            headers = [(b"content-type", b"application/json")]
            await send({"type": "http.response.start", "status": 200, "headers": headers})
            await send({"type": "http.response.body", "body": body})

        return wrapped

    h = await harness(wrap_agent=failing)
    body = await h.rpc("echo", "SendMessage", msg_v10("x"))
    assert body["error"]["code"] == -32004
    assert body["error"]["message"] == "no: [REDACTED:pan]"
    assert h.audit.events[-1].dlp["response"]["rules"] == ["pan"]


def test_manifest_actions(harness: Any) -> None:
    from tests.conftest import build_registry

    doc = agent_doc(build_registry({"echo": {}, "legacy": {}}).agents["echo"])
    agent = parse_agent("a", {**doc, "dlp": {"request": "log"}})
    assert (agent.dlp_request, agent.dlp_response) == ("log", None)
    for bad in ({"request": "redact"}, {"response": "maybe"}, {}, {"rules": []}):
        with pytest.raises(ManifestError, match="dlp"):
            parse_agent("a", {**doc, "dlp": bad})
