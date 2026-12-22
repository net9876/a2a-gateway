"""Live checks against the Azure lab (M4): ``uv run pytest -m live tests/test_deployed.py``.
Skipped unless A2AGW_DEPLOYED_URL is set.

Environment (from the git-ignored .env; scripts/lab-caller-secret.ps1 writes the secrets):
A2AGW_DEPLOYED_URL, A2AGW_LAB_TENANT_ID, A2AGW_LAB_GATEWAY_CLIENT_ID,
A2AGW_LAB_ORCHESTRATOR_CLIENT_ID / _SECRET, A2AGW_LAB_ADMIN_CLIENT_ID / _SECRET.
"""

from __future__ import annotations

import json
import os
import uuid
from typing import Any

import httpx
import pytest

URL = os.environ.get("A2AGW_DEPLOYED_URL", "").rstrip("/")
pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(not URL, reason="A2AGW_DEPLOYED_URL not set (live lab only)"),
]


def token(who: str) -> str:
    tenant = os.environ["A2AGW_LAB_TENANT_ID"]
    resp = httpx.post(
        f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
        data={
            "grant_type": "client_credentials",
            "client_id": os.environ[f"A2AGW_LAB_{who}_CLIENT_ID"],
            "client_secret": os.environ[f"A2AGW_LAB_{who}_SECRET"],
            "scope": f"api://{os.environ['A2AGW_LAB_GATEWAY_CLIENT_ID']}/.default",
        },
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


def send(alias: str, text: str, version: str = "1.0", **headers: str) -> httpx.Response:
    message: dict[str, Any] = {
        "messageId": uuid.uuid4().hex,
        "role": "ROLE_USER",
        "parts": [{"text": text}],
    }
    return httpx.post(
        f"{URL}/agents/{alias}",
        json={"jsonrpc": "2.0", "id": "1", "method": "SendMessage", "params": {"message": message}},
        headers={
            "Authorization": f"Bearer {token('ORCHESTRATOR')}",
            "A2A-Version": version,
            **headers,
        },
        timeout=235,  # above the lab gateway's 180 s downstream limit plus its own cold start
    )


def test_health() -> None:
    assert httpx.get(f"{URL}/readyz", timeout=30).json()["status"] == "ready"


def test_agents_listed() -> None:
    resp = httpx.get(
        f"{URL}/agents", headers={"Authorization": f"Bearer {token('ORCHESTRATOR')}"}, timeout=30
    )
    assert {a["alias"] for a in resp.json()["agents"]} == {"echo", "echo-legacy", "payment-hold"}


@pytest.mark.parametrize("alias", ["echo", "echo-legacy"])
def test_send_message_both_versions(alias: str) -> None:
    resp = send(alias, "hello lab", traceparent=f"00-{uuid.uuid4().hex}-{uuid.uuid4().hex[:16]}-01")
    assert resp.status_code == 200, resp.text
    task = resp.json()["result"]["task"]
    assert task["status"]["state"] == "TASK_STATE_COMPLETED"
    assert "hello lab" in json.dumps(task["artifacts"])


@pytest.mark.req("REG-003")
def test_payment_hold_agent_end_to_end() -> None:
    """Gateway -> agent -> MCP Gateway -> both MiniBank tools, with a real model (ADR 0007)."""
    resp = send("payment-hold", "Why is PAY-1042 on hold?")
    assert resp.status_code == 200, resp.text
    task = resp.json()["result"]["task"]
    assert task["status"]["state"] == "TASK_STATE_COMPLETED", task["status"]
    evidence = next(a for a in task["artifacts"] if a["name"] == "evidence")["parts"][0]["data"]
    assert evidence["status"] == "held"
    assert evidence["reason"] == "BEN_VERIFICATION"
    assert evidence["policy_id"] == "MB-BEN-001"


def test_unknown_agent_is_not_found() -> None:
    assert send("nope", "x").status_code == 404


def test_no_token_is_401() -> None:
    assert httpx.get(f"{URL}/agents", timeout=30).status_code == 401


def test_admin_api_needs_the_admin_role() -> None:
    orchestrator = httpx.get(
        f"{URL}/admin/v1/agents",
        headers={"Authorization": f"Bearer {token('ORCHESTRATOR')}"},
        timeout=30,
    )
    assert orchestrator.status_code == 403
    admin = httpx.get(
        f"{URL}/admin/v1/agents", headers={"Authorization": f"Bearer {token('ADMIN')}"}, timeout=30
    )
    assert admin.status_code == 200, admin.text
