package a2agw.authz_test

import rego.v1

import data.a2agw.authz

reg := {"agents": {
	"echo": {"state": "approved", "allowed_callers": ["orch"], "allowed_roles": ["A2A.Echo"]},
	"payments": {
		"state": "approved", "allowed_callers": ["orch"], "allowed_roles": [],
		"user_roles": ["Pay"], "user_required": true,
	},
	"old": {"state": "suspended", "allowed_callers": ["orch"], "allowed_roles": []},
}}

agent(caller, roles) := {"kind": "agent", "client_id": "cid", "caller": caller, "user_id": null, "roles": roles}

user(roles) := {"kind": "user", "client_id": "host", "caller": null, "user_id": "u1", "roles": roles}

req(p, alias) := {"principal": p, "action": "agent.call", "resource": {"alias": alias}, "context": {}}

test_allowed_caller if {
	d := authz.decision with input as req(agent("orch", []), "echo") with data.a2agw.registry as reg
	d.allow
	d.reason == "caller_allowed"
}

test_role_grants if {
	d := authz.decision with input as req(user(["A2A.Echo"]), "echo") with data.a2agw.registry as reg
	d.allow
	d.reason == "role_allowed"
}

test_user_cannot_use_caller_name if {
	p := object.union(user([]), {"caller": "orch"})
	d := authz.decision with input as req(p, "echo") with data.a2agw.registry as reg
	not d.allow
	d.policy_id == "a2agw.not_allowed"
}

test_other_caller_denied if {
	d := authz.decision with input as req(agent("other", []), "echo") with data.a2agw.registry as reg
	not d.allow
	d.policy_id == "a2agw.not_allowed"
}

test_unknown_agent if {
	d := authz.decision with input as req(agent("orch", []), "nope") with data.a2agw.registry as reg
	d.policy_id == "a2agw.unknown_agent"
	not d.allow
}

test_suspended_agent if {
	d := authz.decision with input as req(agent("orch", []), "old") with data.a2agw.registry as reg
	d.policy_id == "a2agw.agent_not_approved"
	not d.allow
}

test_unknown_action if {
	r := object.union(req(agent("orch", []), "echo"), {"action": "agent.delete"})
	d := authz.decision with input as r with data.a2agw.registry as reg
	d.policy_id == "a2agw.unknown_action"
}

test_no_registry_denies if {
	d := authz.decision with input as req(agent("orch", []), "echo")
	d.policy_id == "a2agw.registry_not_loaded"
	not d.allow
}

# --- agent_for_user: caller AND user (ADR 0015) -------------------------------------------

for_user(caller, roles) := {"kind": "agent_for_user", "client_id": "cid", "caller": caller, "user_id": "u1", "roles": roles}

test_caller_and_user_allowed if {
	d := authz.decision with input as req(for_user("orch", ["Pay"]), "payments") with data.a2agw.registry as reg
	d.allow
	d.reason == "caller_and_user_allowed"
}

test_allowed_caller_for_other_user_denied if {
	d := authz.decision with input as req(for_user("orch", ["A2A.Echo"]), "payments") with data.a2agw.registry as reg
	not d.allow
	d.policy_id == "a2agw.not_allowed"
}

test_allowed_user_through_other_caller_denied if {
	d := authz.decision with input as req(for_user("other", ["Pay"]), "payments") with data.a2agw.registry as reg
	not d.allow
	d.policy_id == "a2agw.not_allowed"
}

test_direct_role_does_not_carry_over_to_acting_caller if {
	d := authz.decision with input as req(for_user("orch", ["A2A.Echo"]), "echo") with data.a2agw.registry as reg
	not d.allow
}

test_user_agent_denied_without_user if {
	d := authz.decision with input as req(agent("orch", ["Pay"]), "payments") with data.a2agw.registry as reg
	not d.allow
	d.policy_id == "a2agw.user_required"
}
