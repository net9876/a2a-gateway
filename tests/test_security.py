"""Security regression tests (SEC-001..004). Each R1 SEC requirement keeps at least one
negative test; ``test_every_r1_sec_requirement_has_tests`` makes CI fail otherwise."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import httpx
import pytest

from a2agw.dataplane.downstream import default_http_client_factory
from tests.conftest import AGENT_URLS, msg_v10

ROOT = Path(__file__).resolve().parent.parent
EVIL = "http://evil.test/"


@pytest.mark.req("SEC-001")
async def test_caller_headers_never_reach_the_agent(harness: Any) -> None:
    h = await harness()
    headers = {
        **h.headers("caller-a"),
        "Cookie": "session=caller-cookie",
        "Proxy-Authorization": "Basic Y2FsbGVyOnNlY3JldA==",
        "A2A-Gateway-Debug": "1",
        "X-Caller-Secret": "caller-only",
    }
    resp = await h.gw.post(
        "/agents/echo",
        json={"jsonrpc": "2.0", "id": "1", "method": "SendMessage", "params": msg_v10("hi")},
        headers=headers,
    )
    assert resp.status_code == 200 and "result" in resp.json()
    seen = h.agents["echo"].requests
    assert seen
    for request in seen:
        assert "cookie" not in request and "proxy-authorization" not in request
        # Only the gateway's own delegation chain (DLG-001), never the caller's headers.
        assert {n for n in request if n.startswith("a2a-gateway-")} <= {"a2a-gateway-chain"}
        assert "x-caller-secret" not in request
        assert request.get("authorization") != headers["Authorization"]


@pytest.mark.req("SEC-002")
async def test_card_cannot_redirect_calls_to_another_host(harness: Any) -> None:
    """The agent's card names evil.test as its interface; the gateway still calls only the
    manifest endpoint, and the card it serves points at the gateway."""
    h = await harness(card_urls={"echo": EVIL})
    body = await h.rpc("echo", "SendMessage", msg_v10("hi"))
    assert body["result"]["task"]["status"]["state"] == "TASK_STATE_COMPLETED"
    hosts = {r["host"] for r in h.agents["echo"].requests}
    assert hosts == {"echo.test"}

    card = (await h.gw.get("/agents/echo/.well-known/agent-card.json", headers=h.headers())).json()
    assert "evil.test" not in str(card)


@pytest.mark.req("SEC-003")
async def test_redirects_from_an_agent_are_not_followed(harness: Any) -> None:
    def redirecting(alias: str, app: Any) -> Any:
        async def wrapped(scope: Any, receive: Any, send: Any) -> None:
            if scope["type"] == "http" and scope["method"] == "POST" and alias == "echo":
                resp = httpx.Response(307, headers={"location": EVIL})
                await send(
                    {
                        "type": "http.response.start",
                        "status": 307,
                        "headers": [(b"location", EVIL.encode())],
                    }
                )
                await send({"type": "http.response.body", "body": resp.content})
                return
            await app(scope, receive, send)

        return wrapped

    h = await harness(wrap_agent=redirecting)
    body = await h.rpc("echo", "SendMessage", msg_v10("hi"))
    assert body["error"]["code"] == -32603  # "The agent could not be reached"
    assert all(r["host"] == "echo.test" for r in h.agents["echo"].requests)


@pytest.mark.req("SEC-003")
def test_production_client_does_not_follow_redirects() -> None:
    from a2agw.registry.manifests import AgentManifest, Credential

    manifest = AgentManifest(
        alias="echo",
        name="echo",
        owner="t",
        state="approved",
        endpoint=AGENT_URLS["echo"],
        card_url=AGENT_URLS["echo"] + ".well-known/agent-card.json",
        card_sha256="unpinned",
        allowed_callers=frozenset(),
        allowed_roles=frozenset(),
        credential=Credential("none"),
    )
    client = default_http_client_factory()(manifest)
    assert client.follow_redirects is False


# --- the guard (SEC-004) ---------------------------------------------------------------

_ROW = re.compile(r"^\| (SEC-\d{3}) \| .* \| (M[^|]*?|S|C) \|\s*$", re.M)
_REQ = re.compile(r"""req\(\s*["']([A-Z]+(?:-[A-Z]+)*-\d{3})["']\s*\)""")
_ALL_IDS = re.compile(r"^\| ((?:[A-Z]+-)+\d{3}) \|", re.M)


def _requirement_rows() -> dict[str, str]:
    text = (ROOT / "docs" / "requirements.md").read_text(encoding="utf-8")
    return dict(_ROW.findall(text))


def _tested_ids() -> set[str]:
    ids: set[str] = set()
    for path in (ROOT / "tests").glob("test_*.py"):
        ids |= set(_REQ.findall(path.read_text(encoding="utf-8")))
    return ids


@pytest.mark.req("SEC-004")
def test_every_r1_sec_requirement_has_tests() -> None:
    rows = _requirement_rows()
    assert rows, "no SEC rows found in docs/requirements.md"
    # Must-haves due by now; "M (M4)" and later wait for their milestone.
    due = {
        sid for sid, prio in rows.items() if re.fullmatch(r"M(?: \(M[0-2][a-z]?\))?", prio.strip())
    }
    missing = sorted(due - _tested_ids())
    assert not missing, f"SEC requirements without a test marked @pytest.mark.req: {missing}"


def test_requirement_markers_name_real_requirements() -> None:
    text = (ROOT / "docs" / "requirements.md").read_text(encoding="utf-8")
    known = set(_ALL_IDS.findall(text))
    unknown = sorted(_tested_ids() - known)
    assert not unknown, (
        f"tests mark requirement IDs that docs/requirements.md does not define: {unknown}"
    )
