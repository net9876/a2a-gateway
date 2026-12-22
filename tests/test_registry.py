"""Registry: manifests (REG-001), pinning (REG-003, acceptance 4), card rewrite (REG-004)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from a2agw.registry.cards import CardError, card_pin
from a2agw.registry.manifests import ManifestError, load_registry
from tests.conftest import GATEWAY, msg_v10

REPO = Path(__file__).resolve().parents[1]


@pytest.mark.req("REG-001")
def test_repository_registry_is_valid() -> None:
    reg = load_registry(REPO / "registry")
    assert reg.agents and reg.callers


def _write(root: Path, kind: str, name: str, data: dict[str, Any]) -> None:
    (root / kind).mkdir(parents=True, exist_ok=True)
    (root / kind / f"{name}.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")


AGENT = {
    "alias": "a1",
    "name": "A1",
    "owner": "team",
    "state": "approved",
    "endpoint": "http://a1.test/",
    "card_url": "http://a1.test/.well-known/agent-card.json",
    "card_sha256": "0" * 64,
    "allowed_callers": ["c1"],
}


@pytest.mark.req("REG-001")
@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"state": "live"}, "state"),
        ({"card_sha256": "abc"}, "card_sha256"),
        ({"allowed_callers": ["ghost"]}, "unknown callers"),
        ({"card_url": "http://elsewhere.test/card.json"}, "same host"),
        ({"extra": 1}, "Additional properties"),
        ({"credential": {"type": "bearer_env"}}, "credential"),
    ],
)
def test_invalid_manifests_are_rejected(
    tmp_path: Path, change: dict[str, Any], message: str
) -> None:
    _write(tmp_path, "callers", "c1", {"name": "c1", "client_id_env": "C1_ID"})
    _write(tmp_path, "agents", "a1", {**AGENT, **change})
    with pytest.raises(ManifestError, match=message):
        load_registry(tmp_path)


def test_pin_ignores_key_order_and_signatures() -> None:
    a = {"name": "x", "skills": [{"id": "s", "name": "S"}], "version": "1"}
    b = {
        "version": "1",
        "skills": [{"name": "S", "id": "s"}],
        "name": "x",
        "signatures": [{"protected": "p"}],
    }
    assert card_pin(a) == card_pin(b)
    assert card_pin(a) != card_pin({**a, "version": "2"})
    with pytest.raises(CardError):
        card_pin({"x": 1.5})


@pytest.mark.req("REG-003")
async def test_wrong_pin_makes_agent_unavailable(harness: Any) -> None:
    h = await harness(echo="f" * 64)
    resp = await h.gw.post(
        "/agents/echo",
        json={"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": msg_v10("x")},
        headers=h.headers(),
    )
    assert resp.status_code == 503
    assert [e.event for e in h.audit.events][:2] == ["registry.pin_mismatch", "access.unavailable"]
    assert h.audit.events[1].reason == "pin_mismatch"


@pytest.mark.req("REG-003")
async def test_card_change_after_pinning_is_detected() -> None:
    import httpx
    from a2a.server.request_handlers.response_helpers import agent_card_to_dict
    from echo_agent import make_card  # type: ignore[import-not-found]

    from a2agw.audit.events import MemorySink
    from a2agw.dataplane.downstream import Catalog
    from tests.conftest import AGENT_URLS, build_registry

    card = agent_card_to_dict(make_card(AGENT_URLS["legacy"], legacy=True))
    registry = build_registry({"echo": {}, "legacy": dict(card)})
    served = {"card": card}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=served["card"])

    now = [0.0]
    audit = MemorySink()
    catalog = Catalog(
        registry,
        public_url=GATEWAY,
        http_factory=lambda _m: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        audit=audit,
        card_ttl_seconds=60,
        clock=lambda: now[0],
    )
    assert await catalog.resolve("legacy") is not None
    served["card"] = {**card, "description": "now does something else"}
    now[0] = 30
    assert await catalog.resolve("legacy") is not None  # within TTL: cached
    now[0] = 61
    assert await catalog.resolve("legacy") is None
    assert catalog.failure_reason("legacy") == "pin_mismatch"
    assert [e.event for e in audit.events] == ["registry.pin_mismatch"]
    await catalog.aclose()


@pytest.mark.req("REG-004")
async def test_gateway_card_hides_downstream(harness: Any) -> None:
    h = await harness()
    for alias in ("echo", "legacy"):
        resp = await h.gw.get(f"/agents/{alias}/.well-known/agent-card.json", headers=h.headers())
        card = resp.json()
        assert "test/" not in resp.text.replace("gw.test", "")  # no echo.test / legacy.test
        assert [
            (i["url"], i["protocolBinding"], i["protocolVersion"])
            for i in card["supportedInterfaces"]
        ] == [
            (f"{GATEWAY}/agents/{alias}", "JSONRPC", "1.0"),
            (f"{GATEWAY}/agents/{alias}", "JSONRPC", "0.3"),
            (f"{GATEWAY}/agents/{alias}", "HTTP+JSON", "1.0"),
        ]
        assert card["url"] == f"{GATEWAY}/agents/{alias}"  # 0.3 field for 0.3 clients
        assert list(card["securitySchemes"]) == ["gatewayBearer"]
        assert "signatures" not in card
