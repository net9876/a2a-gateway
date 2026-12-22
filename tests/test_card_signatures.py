"""Agent Card signatures checked against keys pinned in the manifest (REG-008)."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
import yaml
from a2a.client.card_resolver import parse_agent_card
from a2a.server.request_handlers.response_helpers import agent_card_to_dict
from a2a.types import AgentCard
from a2a.utils.signing import create_agent_card_signer
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa
from echo_agent import make_card
from jwt.algorithms import ECAlgorithm, OKPAlgorithm, RSAAlgorithm

from a2agw import cli
from a2agw.audit.events import MemorySink
from a2agw.dataplane.downstream import Catalog
from a2agw.registry.cards import card_pin
from a2agw.registry.manifests import ManifestError, parse_agent
from a2agw.registry.signatures import CardKey, SignatureRejected, verify_card
from tests.conftest import AGENT_URLS, GATEWAY, agent_doc, build_registry

pytestmark = pytest.mark.req("REG-008")


class Owner:
    """An agent owner with a signing key; ``jwk`` is what goes into the manifest."""

    def __init__(self, kid: str = "owner-1", alg: str = "ES256") -> None:
        self.kid, self.alg = kid, alg
        if alg == "ES256":
            self.private: Any = ec.generate_private_key(ec.SECP256R1())
            text = ECAlgorithm.to_jwk(self.private.public_key())
        elif alg == "EdDSA":
            self.private = ed25519.Ed25519PrivateKey.generate()
            text = OKPAlgorithm.to_jwk(self.private.public_key())
        else:
            self.private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            text = RSAAlgorithm.to_jwk(self.private.public_key())
        doc = {k: v for k, v in json.loads(text).items() if k != "key_ops"}
        self.jwk: dict[str, Any] = {**doc, "kid": kid, "alg": alg}

    @property
    def key(self) -> CardKey:
        return CardKey.parse(json.dumps(self.jwk))

    def sign(self, card: AgentCard, **header: Any) -> AgentCard:
        out = AgentCard()
        out.CopyFrom(card)
        protected: Any = {"alg": self.alg, "kid": self.kid, "typ": "JOSE", **header}
        return create_agent_card_signer(self.private, protected)(out)


def _card() -> AgentCard:
    card = make_card(AGENT_URLS["echo"])
    card.description = "Écho ✓"  # non-ASCII must survive canonicalization
    return card


@pytest.mark.parametrize("alg", ["ES256", "EdDSA", "RS256"])
def test_signature_by_a_pinned_key_is_accepted(alg: str) -> None:
    owner = Owner(alg=alg)
    # As served and fetched: with the 0.3 fields the SDK adds to the JSON.
    served = parse_agent_card(agent_card_to_dict(owner.sign(_card())))
    assert verify_card(served, [Owner("other").key, owner.key]) == "owner-1"


def test_rejections() -> None:
    owner, stranger = Owner(), Owner()  # the stranger uses the same kid
    with pytest.raises(SignatureRejected, match="signature_missing"):
        verify_card(_card(), [owner.key])
    with pytest.raises(SignatureRejected, match="signature_invalid"):
        verify_card(stranger.sign(_card()), [owner.key])
    changed = owner.sign(_card())
    changed.skills[0].description = "Transfer money"
    with pytest.raises(SignatureRejected, match="signature_invalid"):
        verify_card(changed, [owner.key])
    unknown_kid = Owner("nobody").sign(_card())
    with pytest.raises(SignatureRejected, match="signature_invalid"):
        verify_card(unknown_kid, [owner.key])
    garbage = _card()
    garbage.signatures.add(protected="%%%", signature="x")
    with pytest.raises(SignatureRejected, match="signature_invalid"):
        verify_card(garbage, [owner.key])


def test_the_card_cannot_choose_key_or_algorithm() -> None:
    owner, attacker = Owner(alg="RS256"), Owner(alg="RS256")
    # ``jku`` points at the attacker's own key set: never fetched.
    with pytest.raises(SignatureRejected):
        verify_card(attacker.sign(_card(), jku="https://evil.test/jwks.json"), [owner.key])
    # HS256 "signed" with the public key, and alg none.
    card = _card()
    for alg, secret in (("HS256", b"k" * 32), ("none", None)):
        token = jwt.encode({"a": 1}, secret, algorithm=alg, headers={"kid": owner.kid})  # type: ignore[arg-type]
        protected, _, signature = token.split(".")
        card.signatures.add(protected=protected, signature=signature)
    with pytest.raises(SignatureRejected, match="signature_invalid"):
        verify_card(card, [owner.key])


def test_one_valid_signature_is_enough_for_key_rotation() -> None:
    old, new = Owner("old"), Owner("new")
    both = new.sign(old.sign(_card()))
    assert verify_card(both, [old.key]) == "old"
    assert verify_card(both, [new.key]) == "new"


# --- manifest ----------------------------------------------------------------------------


def _doc(*keys: dict[str, Any]) -> dict[str, Any]:
    agent = build_registry({"echo": agent_card_to_dict(_card()), "legacy": {}}).agents["echo"]
    return {**agent_doc(agent), "card_keys": list(keys)}


def test_manifest_keys() -> None:
    owner = Owner()
    agent = parse_agent("a", _doc(owner.jwk))
    assert [k.kid for k in agent.card_keys] == ["owner-1"]
    assert agent == parse_agent("a", _doc(owner.jwk))
    assert agent != parse_agent("a", _doc(Owner().jwk))  # a new key re-resolves the agent


def test_unsafe_manifest_keys_are_refused() -> None:
    good = Owner().jwk
    small = rsa.generate_private_key(public_exponent=65537, key_size=1024)  # noqa: S505
    weak = {k: v for k, v in json.loads(RSAAlgorithm.to_jwk(small.public_key())).items()}
    weak.pop("key_ops", None)
    for keys, message in (
        ([{**good, "d": "private"}], "Additional properties"),
        ([{"kty": "oct", "kid": "s", "k": "c2VjcmV0"}], "card_keys"),
        ([{**good, "x": "AA"}], "not a usable public key"),
        ([{**weak, "kid": "weak"}], "2048"),
        ([good, good], "every kid"),
        ([], "card_keys"),
    ):
        with pytest.raises(ManifestError, match=message):
            parse_agent("a", _doc(*keys))


# --- gateway -----------------------------------------------------------------------------


async def test_signature_is_checked_on_every_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ECHO_DOWNSTREAM_TOKEN", "t")
    owner = Owner()
    served = {"card": agent_card_to_dict(owner.sign(_card()))}
    registry = build_registry({"echo": served["card"], "legacy": {}})
    agents = {"echo": replace(registry.agents["echo"], card_keys=(owner.key,))}
    now = [0.0]
    audit = MemorySink()
    transport = httpx.MockTransport(lambda _r: httpx.Response(200, json=served["card"]))
    catalog = Catalog(
        replace(registry, agents=agents),
        public_url=GATEWAY,
        http_factory=lambda m: httpx.AsyncClient(transport=transport),
        audit=audit,
        card_ttl_seconds=60,
        clock=lambda: now[0],
    )
    agent = await catalog.resolve("echo")
    assert agent is not None and not agent.card.signatures

    # Same content, so the same pin; only the signature is gone.
    served["card"] = {k: v for k, v in served["card"].items() if k != "signatures"}
    now[0] = 61
    assert await catalog.resolve("echo") is None
    assert catalog.failure_reason("echo") == "signature_missing"
    assert [(e.event, e.reason) for e in audit.events] == [
        ("registry.signature_rejected", "signature_missing")
    ]
    await catalog.aclose()


@pytest.mark.req("REG-006")
async def test_cli_offers_no_pin_for_an_unsigned_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    owner = Owner()
    doc = {**_doc(owner.jwk), "allowed_callers": []}
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "echo.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    monkeypatch.setenv("A2AGW_REGISTRY_DIR", str(tmp_path))
    changed = _card()
    changed.version = "2.0.0"
    signed = agent_card_to_dict(owner.sign(changed))
    unsigned = {k: v for k, v in signed.items() if k != "signatures"}
    served = {"card": unsigned}
    real = httpx.AsyncClient
    transport = httpx.MockTransport(lambda _r: httpx.Response(200, json=served["card"]))
    monkeypatch.setattr("a2agw.cli.httpx.AsyncClient", lambda **_kw: real(transport=transport))

    assert await cli._pin("echo") == 1
    out = capsys.readouterr()
    assert "signature_missing" in out.err and card_pin(unsigned) not in out.out + out.err

    served["card"] = signed
    assert await cli._pin("echo") == 0
    out = capsys.readouterr().out
    assert "signature valid (kid owner-1)" in out and card_pin(signed) in out
