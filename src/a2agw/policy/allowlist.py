"""Default-deny allow-list policy (AUZ-001)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from a2agw.identity.principal import Principal
from a2agw.registry.manifests import AgentManifest


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    allowed: bool
    reason: str


class AccessPolicy(Protocol):
    def decide(self, principal: Principal, agent: AgentManifest) -> PolicyDecision: ...


class AllowListPolicy:
    """Allow a registered caller named in ``allowed_callers``, or a principal holding one of
    the agent's ``allowed_roles``. Everything else is denied."""

    def decide(self, principal: Principal, agent: AgentManifest) -> PolicyDecision:
        if agent.state != "approved":
            return PolicyDecision(False, f"agent_{agent.state}")
        if principal.caller is not None and principal.caller in agent.allowed_callers:
            return PolicyDecision(True, "caller_allowed")
        if principal.roles & agent.allowed_roles:
            return PolicyDecision(True, "role_allowed")
        return PolicyDecision(False, "not_allowed")
