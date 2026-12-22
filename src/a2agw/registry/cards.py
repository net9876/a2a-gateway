"""Agent Card pinning and rewriting (REG-003, REG-004, SEC-002).

The pin is the SHA-256 of the card as the agent serves it, canonicalised per RFC 8785 (JCS)
with ``signatures`` removed (architecture D4). Cards hold only strings, booleans, integers,
arrays and objects; a float in a card is rejected rather than canonicalised approximately.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, cast

from a2a.types import (
    AgentCard,
    AgentInterface,
    HTTPAuthSecurityScheme,
    SecurityRequirement,
    SecurityScheme,
)
from a2a.utils.constants import PROTOCOL_VERSION_0_3, PROTOCOL_VERSION_1_0, TransportProtocol

GATEWAY_SCHEME = "gatewayBearer"


class CardError(ValueError):
    pass


def _canon(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return json.dumps(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        raise CardError("floating-point numbers are not supported in pinned cards")
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list):
        return "[" + ",".join(_canon(v) for v in cast(list[Any], value)) + "]"
    if isinstance(value, dict):
        items = cast(dict[str, Any], value)
        # JCS orders keys by UTF-16 code units.
        keys = sorted(items, key=lambda k: k.encode("utf-16-be"))
        return "{" + ",".join(f"{_canon(k)}:{_canon(items[k])}" for k in keys) + "}"
    raise CardError(f"unsupported JSON value of type {type(value).__name__}")


def card_pin(card_json: dict[str, Any]) -> str:
    body = {k: v for k, v in card_json.items() if k != "signatures"}
    return hashlib.sha256(_canon(body).encode("utf-8")).hexdigest()


def downstream_card(card: AgentCard, endpoint: str) -> tuple[AgentCard, str]:
    """Card the gateway's client uses: one interface at the manifest endpoint.

    JSON-RPC 1.0 if the agent offers it, else JSON-RPC 0.3 (PROTO-002), else HTTP+JSON 1.0
    (PROTO-006). Interface URLs from the card are ignored; only the manifest endpoint is
    called (SEC-002).
    """
    versions = {
        (i.protocol_version or PROTOCOL_VERSION_0_3)
        for i in card.supported_interfaces
        if i.protocol_binding == TransportProtocol.JSONRPC.value
    }
    binding = TransportProtocol.JSONRPC
    if PROTOCOL_VERSION_1_0 in versions or "1.0.0" in versions:
        version = PROTOCOL_VERSION_1_0
    elif any(v.startswith("0.3") for v in versions):
        version = PROTOCOL_VERSION_0_3
    elif any(
        i.protocol_binding == TransportProtocol.HTTP_JSON.value
        and i.protocol_version in (PROTOCOL_VERSION_1_0, "1.0.0")
        for i in card.supported_interfaces
    ):
        binding, version = TransportProtocol.HTTP_JSON, PROTOCOL_VERSION_1_0
    else:
        raise CardError("agent offers no JSON-RPC (1.0, 0.3) or HTTP+JSON (1.0) interface")
    out = AgentCard()
    out.CopyFrom(card)
    del out.supported_interfaces[:]
    out.supported_interfaces.append(
        AgentInterface(
            url=endpoint,
            protocol_binding=binding.value,
            protocol_version=version,
        )
    )
    return out, version


def gateway_card(card: AgentCard, gateway_url: str) -> AgentCard:
    """Card served to callers (REG-004): gateway interfaces and security, no downstream URL."""
    out = AgentCard()
    out.CopyFrom(card)
    del out.supported_interfaces[:]
    for binding, version in (
        (TransportProtocol.JSONRPC, PROTOCOL_VERSION_1_0),
        (TransportProtocol.JSONRPC, PROTOCOL_VERSION_0_3),
        (TransportProtocol.HTTP_JSON, PROTOCOL_VERSION_1_0),
    ):
        out.supported_interfaces.append(
            AgentInterface(
                url=gateway_url,
                protocol_binding=binding.value,
                protocol_version=version,
            )
        )
    out.security_schemes.clear()
    out.security_schemes[GATEWAY_SCHEME].CopyFrom(
        SecurityScheme(
            http_auth_security_scheme=HTTPAuthSecurityScheme(
                scheme="Bearer",
                bearer_format="JWT",
                description="Entra ID access token for the A2A Gateway",
            )
        )
    )
    del out.security_requirements[:]
    req = SecurityRequirement()
    req.schemes[GATEWAY_SCHEME].SetInParent()
    out.security_requirements.append(req)
    for skill in out.skills:
        del skill.security_requirements[:]
    # The gateway changed the card, so the agent's signatures no longer apply.
    del out.signatures[:]
    # Not offered through the gateway in R1 (requirements §1.3, PROTO-003).
    out.capabilities.push_notifications = False
    out.capabilities.extended_agent_card = False
    return out
