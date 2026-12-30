"""The lab registry (deploy/lab/registry) is valid and pinned to the fixture cards."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from a2a.server.request_handlers.response_helpers import agent_card_to_dict

from a2agw.registry.cards import card_pin
from a2agw.registry.manifests import load_registry

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "examples"))
from echo_agent import make_card  # noqa: E402

sys.path.insert(0, str(ROOT / "agents"))
from payment_hold.specialist import KINDS  # noqa: E402
from payment_hold.specialist import make_card as specialist_card  # noqa: E402

pytestmark = pytest.mark.req("REG-003")


def test_lab_registry_is_valid_and_pinned() -> None:
    registry = load_registry(ROOT / "deploy" / "lab" / "registry")
    specialists = {"payment-lead", "fraud-check", "compliance-check"}
    assert set(registry.agents) == {
        "echo",
        "echo-legacy",
        "payment-hold",
        "payment-hold-user",
        *specialists,
    }
    for alias in specialists:  # ADR 0016
        manifest = registry.agents[alias]
        card = agent_card_to_dict(specialist_card(KINDS[alias], manifest.endpoint))
        assert manifest.card_sha256 == card_pin(card), alias
        assert manifest.requires_grant
    assert set(registry.tasks) == {"explain-payment-hold", "release-payment"}
    for alias, legacy in (("echo", False), ("echo-legacy", True)):
        manifest = registry.agents[alias]
        card = agent_card_to_dict(make_card(manifest.endpoint, legacy=legacy))
        assert manifest.card_sha256 == card_pin(card), alias
    assert set(registry.callers) == {
        "lab-orchestrator",
        "lab-chat-orchestrator",
        "lab-chat-user",
        "lab-admin",
        "lab-payment-lead",
        "lab-fraud-check",
        "lab-mcp-gateway",
        "lab-model-gateway",
    }
