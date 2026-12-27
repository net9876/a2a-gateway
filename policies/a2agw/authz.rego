# Baseline authorization policy for the A2A Gateway (AUZ-001, AUZ-003, AUZ-004).
#
# Input (PEP/PDP contract):
#   {"principal": {"kind": "agent" | "user" | "agent_for_user", "client_id": "...", "caller": "<name>" | null,
#                  "user_id": "<oid>" | null, "roles": [...]},
#    "action": "agent.call" | "agent.discover",
#    "resource": {"alias": "..."},
#    "context": {"request_id": "...", "method": "SendMessage" | ...}}
#
# Message content is never part of the input (AUZ-004).
#
# Data pushed by the gateway: data.a2agw.registry.agents[alias] =
#   {"state": "approved", "allowed_callers": [...], "allowed_roles": [...],
#    "user_roles": [...], "user_required": bool}
#
# agent_for_user (ADR 0015) needs both: the caller in allowed_callers and a role of the user
# in user_roles. user_required: the agent is called with the user's token, never without one.
#
# Every decision is {"allow": bool, "policy_id": "...", "reason": "..."}; default deny.
package a2agw.authz

import rego.v1

# Reference only data.a2agw.registry, not the whole data tree (avoids rego_recursion_error).
default registry := null

registry := data.a2agw.registry

actions := {"agent.call", "agent.discover"}

default decision := {
	"allow": false,
	"policy_id": "a2agw.default_deny",
	"reason": "no rule allowed the request",
}

decision := object.union({"allow": false}, reasons[0]) if {
	reasons := deny_reasons(input)
	count(reasons) > 0
}

decision := {"allow": true, "policy_id": "a2agw.allow", "reason": grant} if {
	count(deny_reasons(input)) == 0
	grant := grant_reason(input)
}

# --- Ordered deny reasons: the first that applies names the decision --------------------

deny_reasons(req) := [r |
	some r in [
		_registry_missing,
		_unknown_action(req),
		_unknown_agent(req),
		_agent_state(req),
		_user_required(req),
		_no_grant(req),
	]
	r != null
]

_registry_missing := {"policy_id": "a2agw.registry_not_loaded", "reason": "registry data not loaded"} if {
	registry == null
} else := null

_unknown_action(req) := {"policy_id": "a2agw.unknown_action", "reason": "unknown action"} if {
	not req.action in actions
} else := null

_unknown_agent(req) := {"policy_id": "a2agw.unknown_agent", "reason": "unknown agent"} if {
	registry != null
	not registry.agents[req.resource.alias]
} else := null

_agent_state(req) := {"policy_id": "a2agw.agent_not_approved", "reason": sprintf("agent is %s", [state])} if {
	state := registry.agents[req.resource.alias].state
	state != "approved"
} else := null

_user_required(req) := {"policy_id": "a2agw.user_required", "reason": "agent is only for a signed-in user"} if {
	registry.agents[req.resource.alias].user_required == true
	not has_user(req)
} else := null

has_user(req) if {
	is_string(req.principal.user_id)
	req.principal.user_id != ""
}

_no_grant(req) := {"policy_id": "a2agw.not_allowed", "reason": "caller is not allowed to call this agent"} if {
	registry.agents[req.resource.alias]
	not grant_reason(req)
} else := null

# --- Grants ------------------------------------------------------------------------------

grant_reason(req) := "caller_allowed" if {
	req.principal.kind == "agent"
	req.principal.caller in registry.agents[req.resource.alias].allowed_callers
} else := "caller_and_user_allowed" if {
	req.principal.kind == "agent_for_user"
	req.principal.caller in registry.agents[req.resource.alias].allowed_callers
	some role in req.principal.roles
	role in registry.agents[req.resource.alias].user_roles
} else := "role_allowed" if {
	req.principal.kind != "agent_for_user"
	some role in req.principal.roles
	role in registry.agents[req.resource.alias].allowed_roles
}
