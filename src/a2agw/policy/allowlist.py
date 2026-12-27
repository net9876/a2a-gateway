"""In-process allow-list policy: the same rules as ``policies/a2agw/authz.rego``.

Used when no OPA URL is configured (local runs, tests). Default deny, same policy IDs, so
audit records read the same whichever PDP answered.
"""

from __future__ import annotations

from typing import Any, cast

from a2agw.policy.pdp import Decision


class AllowListPolicy:
    def __init__(self) -> None:
        self._agents: dict[str, dict[str, Any]] | None = None

    async def load_data(self, data: dict[str, Any]) -> None:
        self._agents = cast(dict[str, dict[str, Any]], data.get("agents", {}))

    async def decide(self, request: dict[str, Any]) -> Decision:
        if self._agents is None:
            return Decision(False, "a2agw.registry_not_loaded", "registry data not loaded")
        if request.get("action") not in ("agent.call", "agent.discover"):
            return Decision(False, "a2agw.unknown_action", "unknown action")
        alias = request.get("resource", {}).get("alias")
        agent = self._agents.get(alias) if isinstance(alias, str) else None
        if agent is None:
            return Decision(False, "a2agw.unknown_agent", "unknown agent")
        if agent.get("state") != "approved":
            return Decision(False, "a2agw.agent_not_approved", f"agent is {agent.get('state')}")
        p = cast(dict[str, Any], request.get("principal", {}))
        if agent.get("user_required") and not p.get("user_id"):
            return Decision(False, "a2agw.user_required", "agent is only for a signed-in user")
        kind, roles = p.get("kind"), set(cast(list[str], p.get("roles", [])))
        caller_allowed = p.get("caller") in agent.get("allowed_callers", [])
        if kind == "agent_for_user":  # intersection: the caller AND the user (ADR 0015)
            if caller_allowed and roles & set(agent.get("user_roles", [])):
                return Decision(True, "a2agw.allow", "caller_and_user_allowed")
            return Decision(False, "a2agw.not_allowed", "caller is not allowed to call this agent")
        if kind == "agent" and caller_allowed:
            return Decision(True, "a2agw.allow", "caller_allowed")
        if roles & set(agent.get("allowed_roles", [])):
            return Decision(True, "a2agw.allow", "role_allowed")
        return Decision(False, "a2agw.not_allowed", "caller is not allowed to call this agent")

    async def aclose(self) -> None:
        return None
