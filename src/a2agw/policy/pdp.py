"""Policy decision point port (AUZ-001, AUZ-003). Pattern from MCP Gateway ``policy/pdp.py``.

The gateway asks one question per request: may this principal ``agent.call`` (or
``agent.discover``) this alias? Every decision names the policy that made it. The gateway
fails closed: a PDP that cannot answer denies (``gateway.pdp_unavailable``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Protocol, cast

from a2agw.identity.principal import Principal
from a2agw.registry.manifests import Registry

PDP_UNAVAILABLE = "gateway.pdp_unavailable"

Action = Literal["agent.call", "agent.discover"]


@dataclass(frozen=True, slots=True)
class Decision:
    allow: bool
    policy_id: str
    reason: str = ""

    @property
    def unavailable(self) -> bool:
        return self.policy_id == PDP_UNAVAILABLE

    @classmethod
    def from_doc(cls, doc: Any) -> Decision:
        if not isinstance(doc, dict):
            return deny_unavailable("PDP returned no decision")
        d = cast(dict[str, Any], doc)
        policy_id = d.get("policy_id")
        return cls(
            allow=d.get("allow") is True,
            policy_id=str(policy_id) if policy_id else PDP_UNAVAILABLE,
            reason=str(d.get("reason", "")),
        )


def deny_unavailable(reason: str) -> Decision:
    return Decision(False, PDP_UNAVAILABLE, reason)


def policy_input(
    principal: Principal, action: Action, alias: str, request_id: str
) -> dict[str, Any]:
    """The PEP/PDP contract (``policies/a2agw/authz.rego``). No message content (AUZ-004)."""
    return {
        "principal": {
            "kind": principal.kind,
            "client_id": principal.client_id,
            "caller": principal.caller,
            "user_id": principal.user_id,
            "roles": sorted(principal.roles),
        },
        "action": action,
        "resource": {"alias": alias},
        "context": {"request_id": request_id},
    }


def registry_data(registry: Registry) -> dict[str, Any]:
    """What the policies read as ``data.a2agw.registry``."""
    return {
        "agents": {
            a.alias: {
                "state": a.state,
                "owner": a.owner,
                "allowed_callers": sorted(a.allowed_callers),
                "allowed_roles": sorted(a.allowed_roles),
                "user_roles": sorted(a.user_roles),
                "user_required": a.credential.type == "obo",
            }
            for a in registry.agents.values()
        }
    }


class AccessPolicy(Protocol):
    async def decide(self, request: dict[str, Any]) -> Decision: ...

    async def load_data(self, data: dict[str, Any]) -> None:
        """Receive registry data (``registry_data``) the policy reads."""
        ...

    async def aclose(self) -> None: ...
