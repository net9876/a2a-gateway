"""Delegation chain: signed root, path and holder; depth and loop checks (DLG-001)."""

from __future__ import annotations

import time
import uuid
from typing import Any

import pytest

from a2agw.dataplane.delegation import HEADER, Chain, ChainSigner, Rejection, extend
from a2agw.registry.manifests import ManifestError, build_registry, read_documents
from tests.conftest import CHAIN_KEY, msg_v10, write_registry

pytestmark = pytest.mark.req("DLG-001")

SIGNER = ChainSigner([CHAIN_KEY])


def chain(*path: str, root: str = "root-1", expires: float | None = None) -> str:
    return SIGNER.encode(
        Chain(root=root, path=path, expires=expires if expires is not None else time.time() + 60)
    )


async def send(h: Any, alias: str, caller: str, header: str | None = None) -> Any:
    headers = h.headers(caller)
    if header is not None:
        headers[HEADER] = header
    return await h.gw.post(
        f"/agents/{alias}",
        json={"jsonrpc": "2.0", "id": "1", "method": "SendMessage", "params": msg_v10("hi")},
        headers=headers,
    )


def sent_chain(h: Any, alias: str) -> Chain:
    """The chain the agent received on its last JSON-RPC call."""
    posted = [r for r in h.agents[alias].requests if HEADER.lower() in r]
    assert posted, "the agent got no chain header"
    decoded = SIGNER.decode(posted[-1][HEADER.lower()])
    assert isinstance(decoded, Chain)
    return decoded


# ---- the signer ---------------------------------------------------------------------------


def test_round_trip_and_key_rotation() -> None:
    value = chain("a", "b")
    decoded = SIGNER.decode(value)
    assert isinstance(decoded, Chain)
    assert (decoded.root, decoded.path, decoded.holder, decoded.depth) == (
        "root-1",
        ("a", "b"),
        "b",
        2,
    )
    rotated = ChainSigner(["n" * 32, CHAIN_KEY])
    assert isinstance(rotated.decode(value), Chain)  # old key still verifies
    assert isinstance(SIGNER.decode(rotated.encode(rotated.new_root(None))), Rejection)


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("v1.e30.AAAA", "bad_signature"),
        ("garbage", "malformed"),
        ("v2." + chain("a").partition(".")[2], "malformed"),
        (chain("a", expires=time.time() - 1), "expired"),
        (ChainSigner(["x" * 32]).encode(Chain("r", ("a",), time.time() + 60)), "bad_signature"),
    ],
)
def test_rejected_values(value: str, reason: str) -> None:
    decoded = SIGNER.decode(value)
    assert isinstance(decoded, Rejection)
    assert (decoded.code, decoded.reason, decoded.status) == (
        "invalid_delegation_chain",
        reason,
        400,
    )


def test_tampered_path_is_rejected() -> None:
    import base64
    import json

    version, body, sig = chain("a").split(".")
    payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    payload["p"] = []
    forged = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    assert isinstance(SIGNER.decode(f"{version}.{forged}.{sig}"), Rejection)


def test_short_keys_are_refused() -> None:
    with pytest.raises(ValueError, match="32 bytes"):
        ChainSigner(["short"])


def test_extend_rules() -> None:
    def ext(header: str | None, caller_agent: str | None, target: str, depth: int = 4) -> Any:
        return extend(SIGNER, header, caller_agent=caller_agent, target=target, max_depth=depth)

    root = ext(None, None, "a")
    assert isinstance(root, Chain) and root.path == ("a",)
    from_agent = ext(None, "o", "a")
    assert isinstance(from_agent, Chain) and from_agent.path == ("o", "a")
    assert ext(None, "o", "o").code == "delegation_loop"
    child = ext(chain("a"), "a", "b")
    assert isinstance(child, Chain) and (child.root, child.path) == ("root-1", ("a", "b"))
    assert ext(chain("a", "b"), "b", "a").code == "delegation_loop"
    assert ext(chain("a", "b", "c", "d"), "d", "e").code == "delegation_depth_exceeded"
    assert isinstance(ext(chain("a", "b", "c"), "c", "d"), Chain)
    assert ext(chain("a"), "b", "c").reason == "holder_mismatch"
    assert ext(chain("a"), None, "c").reason == "holder_mismatch"


# ---- through the gateway --------------------------------------------------------------------


async def test_root_call_starts_a_chain(harness: Any) -> None:
    h = await harness()
    resp = await send(h, "echo", "caller-a")
    assert resp.status_code == 200 and "result" in resp.json()
    sent = sent_chain(h, "echo")
    assert sent.path == ("echo",) and len(sent.root) == 32
    call = [e for e in h.audit.events if e.event == "a2a.call"][-1]
    assert (call.root_id, call.depth) == (sent.root, 1)


async def test_agent_passes_the_chain_on(harness: Any) -> None:
    """caller-b runs the agent 'legacy': legacy received a chain and calls echo with it."""
    h = await harness(caller_agents={"caller-b": "legacy"})
    resp = await send(h, "echo", "caller-b", chain("legacy", root="root-7"))
    assert resp.status_code == 200, resp.text
    sent = sent_chain(h, "echo")
    assert (sent.root, sent.path) == ("root-7", ("legacy", "echo"))
    call = [e for e in h.audit.events if e.event == "a2a.call"][-1]
    assert (call.root_id, call.depth) == ("root-7", 2)


async def test_agent_without_chain_is_the_first_hop(harness: Any) -> None:
    h = await harness(caller_agents={"caller-b": "legacy"})
    assert (await send(h, "echo", "caller-b")).status_code == 200
    assert sent_chain(h, "echo").path == ("legacy", "echo")
    loop = await send(h, "legacy", "caller-b")
    assert (loop.status_code, loop.json()) == (403, {"error": "delegation_loop"})


async def test_loop_is_refused_before_the_agent(harness: Any) -> None:
    h = await harness(caller_agents={"caller-b": "legacy"})
    before = len(h.agents["echo"].requests)
    resp = await send(h, "echo", "caller-b", chain("echo", "legacy"))
    assert (resp.status_code, resp.json()) == (403, {"error": "delegation_loop"})
    assert len(h.agents["echo"].requests) == before
    event = h.audit.events[-1]
    assert (event.event, event.policy_id, event.reason, event.caller) == (
        "delegation.rejected",
        "a2agw.delegation_loop",
        "loop",
        "caller-b",
    )


async def test_depth_limit(harness: Any) -> None:
    h = await harness(
        caller_agents={"caller-b": "legacy"}, settings_extra={"max_delegation_depth": 2}
    )
    resp = await send(h, "echo", "caller-b", chain("x", "legacy"))
    assert (resp.status_code, resp.json()) == (403, {"error": "delegation_depth_exceeded"})
    assert (await send(h, "echo", "caller-b", chain("legacy"))).status_code == 200


@pytest.mark.parametrize("caller", ["caller-a", "caller-b"])
async def test_chain_of_another_agent_is_refused(harness: Any, caller: str) -> None:
    """caller-a runs no agent; caller-b runs legacy but presents echo's chain."""
    h = await harness(caller_agents={"caller-b": "legacy"})
    resp = await send(h, "legacy", caller, chain("echo"))
    assert (resp.status_code, resp.json()) == (400, {"error": "invalid_delegation_chain"})
    assert h.audit.events[-1].reason == "holder_mismatch"


async def test_forged_chain_is_refused(harness: Any) -> None:
    h = await harness(caller_agents={"caller-b": "legacy"})
    forged = ChainSigner(["f" * 32]).encode(Chain("r", ("legacy",), time.time() + 60))
    resp = await send(h, "echo", "caller-b", forged)
    assert resp.status_code == 400
    assert h.audit.events[-1].reason == "bad_signature"


async def test_unknown_agent_still_looks_not_found(harness: Any) -> None:
    """The policy runs first, so a bad chain never reveals whether an alias exists."""
    h = await harness()
    resp = await send(h, "nope", "caller-a", "garbage")
    assert resp.status_code == 404


async def test_caller_chain_header_is_never_forwarded(harness: Any) -> None:
    """The agent gets the gateway's chain, not the caller's value."""
    h = await harness(caller_agents={"caller-b": "legacy"})
    value = chain("legacy", root="root-9")
    assert (await send(h, "echo", "caller-b", value)).status_code == 200
    received = [r[HEADER.lower()] for r in h.agents["echo"].requests if HEADER.lower() in r]
    assert received[-1] != value


async def test_streams_and_task_calls_carry_the_chain(harness: Any) -> None:
    h = await harness()
    events = await h.stream("echo", "SendStreamingMessage", msg_v10("hi"))
    task_id = events[0]["result"]["task"]["id"]
    out = await h.rpc("echo", "GetTask", {"id": task_id})
    assert "result" in out
    posts = [
        r
        for r in h.agents["echo"].requests
        if r.get("content-type", "").startswith("application/json")
    ]
    assert len(posts) >= 2 and all(HEADER.lower() in r for r in posts)


def test_caller_agent_link_is_cross_checked(tmp_path: Any) -> None:
    from a2agw.registry.manifests import CallerManifest, Registry

    write_registry(
        tmp_path,
        Registry(agents={}, callers={"c1": CallerManifest("c1", "C1_ID", agent="ghost")}),
    )
    with pytest.raises(ManifestError, match="unknown agent 'ghost'"):
        build_registry(read_documents(tmp_path))


def test_new_roots_are_unique() -> None:
    assert len({SIGNER.new_root(None).root for _ in range(100)}) == 100
    assert uuid.UUID(SIGNER.new_root(None).root)
