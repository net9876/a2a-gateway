"""Registry manifests: YAML files under ``registry/agents`` and ``registry/callers`` (REG-001).

Client IDs are never written in manifests; a caller names the environment variable that
holds its client ID (``client_id_env``), so the repository stays publish-safe (NFR-PUB-001).
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlsplit

import jsonschema
import yaml

from a2agw.registry.signatures import CardKey, CardKeyError
from a2agw.taskgrants.policy import TASK_SCHEMA, TaskPolicy, TaskPolicyError, parse_task

AgentState = Literal["pending", "approved", "suspended", "retired"]

_NAME = r"^[a-z0-9][a-z0-9-]{1,39}$"

_TOOLS: dict[str, Any] = {
    "type": "array",
    "maxItems": 100,
    "uniqueItems": True,
    "items": {"type": "string", "pattern": r"^[A-Za-z0-9_-]+\.[A-Za-z0-9_.-]+$"},
}

AGENT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["alias", "name", "owner", "state", "endpoint", "card_url", "card_sha256"],
    "properties": {
        "alias": {"type": "string", "pattern": _NAME},
        "name": {"type": "string", "minLength": 1},
        "owner": {"type": "string", "minLength": 1},
        "state": {"enum": ["pending", "approved", "suspended", "retired"]},
        "endpoint": {"type": "string", "pattern": "^https?://"},
        "card_url": {"type": "string", "pattern": "^https?://"},
        "card_sha256": {"type": "string", "pattern": "^([0-9a-f]{64}|unpinned)$"},
        "allowed_callers": {"type": "array", "items": {"type": "string", "pattern": _NAME}},
        "allowed_roles": {"type": "array", "items": {"type": "string", "minLength": 1}},
        # Users an acting caller (on_behalf_of) may call this agent for (ADR 0015).
        "user_roles": {"type": "array", "items": {"type": "string", "minLength": 1}},
        # Works only on a task grant (ADR 0016): no call and no discovery without one.
        "requires_grant": {"type": "boolean"},
        # Limits the agent inherits, signed for the MCP gateway it uses (ADR 0015).
        "delegation": {
            "type": "object",
            "additionalProperties": False,
            "required": ["audience", "actor_env", "tools"],
            "properties": {
                "audience": {"type": "string", "minLength": 1},
                "actor_env": {"type": "string", "pattern": "^[A-Z][A-Z0-9_]*$"},
                "tools": _TOOLS,
            },
        },
        "credential": {
            "oneOf": [
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["type", "scope"],
                    "properties": {
                        "type": {"const": "obo"},
                        "scope": {"type": "string", "pattern": "^api://[A-Za-z0-9._/-]{1,200}$"},
                    },
                },
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["type"],
                    "properties": {"type": {"const": "none"}},
                },
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["type", "env"],
                    "properties": {
                        "type": {"const": "bearer_env"},
                        "env": {"type": "string", "pattern": "^[A-Z][A-Z0-9_]*$"},
                    },
                },
            ]
        },
        # Actions for secrets and card numbers, instead of the deployment's (SEC-005).
        "dlp": {
            "type": "object",
            "additionalProperties": False,
            "minProperties": 1,
            "properties": {
                "request": {"enum": ["block", "log", "off"]},
                "response": {"enum": ["block", "redact", "log", "off"]},
            },
        },
        # Public keys (JWK) the agent's owner signs the card with (REG-008). Listing any makes
        # a valid signature required. Private and symmetric keys do not fit this schema.
        "card_keys": {
            "type": "array",
            "minItems": 1,
            "maxItems": 5,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["kty", "kid"],
                "properties": {
                    "kty": {"enum": ["EC", "OKP", "RSA"]},
                    "kid": {"type": "string", "minLength": 1},
                    "alg": {"type": "string"},
                    "use": {"const": "sig"},
                    **{name: {"type": "string"} for name in ("crv", "x", "y", "n", "e")},
                },
            },
        },
        # Calls need a signed human approval and a grant for this agent (GRT-002, ADR 0009).
        "protected": {
            "type": "object",
            "additionalProperties": False,
            "required": ["action", "audience", "max_amount_minor", "currencies"],
            "properties": {
                "action": {"type": "string", "minLength": 1},
                "audience": {"type": "string", "minLength": 1},
                "max_amount_minor": {"type": "integer", "minimum": 1},
                "currencies": {
                    "type": "array",
                    "minItems": 1,
                    "items": {"type": "string", "pattern": "^[A-Z]{3}$"},
                },
            },
        },
    },
}

CALLER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["name", "client_id_env"],
    "properties": {
        "name": {"type": "string", "pattern": _NAME},
        "description": {"type": "string"},
        "client_id_env": {"type": "string", "pattern": "^[A-Z][A-Z0-9_]*$"},
        "agent": {"type": "string", "pattern": _NAME},
        # Acts for signed-in users, and only for them (ADR 0015).
        "on_behalf_of": {"type": "boolean"},
        # The most any agent may use at the MCP gateway when called through this caller.
        "tools": _TOOLS,
    },
}


class ManifestError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Credential:
    type: Literal["none", "bearer_env", "obo"]
    env: str | None = None
    scope: str | None = None
    """``obo``: the agent's delegated scope; the call carries a token for the user."""

    def bearer(self) -> str | None:
        """Downstream credential value; never logged (IDN-003/004)."""
        if self.type == "bearer_env" and self.env:
            value = os.environ.get(self.env)
            if not value:
                raise ManifestError(f"credential environment variable {self.env} is not set")
            return value
        return None


@dataclass(frozen=True, slots=True)
class Protected:
    """Local policy for an agent that acts only on a signed human approval (GRT-002)."""

    action: str
    audience: str
    """The service that executes the action and verifies the grants again."""
    max_amount_minor: int
    currencies: frozenset[str]


@dataclass(frozen=True, slots=True)
class DelegationRule:
    """What the agent may use at the MCP gateway for a user (ADR 0015)."""

    audience: str
    actor_env: str
    """Environment variable with the agent's own client ID, which the limits are bound to."""
    tools: frozenset[str]

    def actor(self) -> str | None:
        return os.environ.get(self.actor_env) or None


@dataclass(frozen=True, slots=True)
class AgentManifest:
    alias: str
    name: str
    owner: str
    state: AgentState
    endpoint: str
    card_url: str
    card_sha256: str
    allowed_callers: frozenset[str]
    allowed_roles: frozenset[str]
    credential: Credential
    protected: Protected | None = None
    user_roles: frozenset[str] = frozenset()
    delegation: DelegationRule | None = None
    requires_grant: bool = False
    """Reached only along a path of a task policy, with a grant (ADR 0016)."""
    card_keys: tuple[CardKey, ...] = ()
    """Keys the card must be signed with, one valid signature at least; empty: not checked."""

    dlp_request: Literal["block", "log", "off"] | None = None
    dlp_response: Literal["block", "redact", "log", "off"] | None = None
    """DLP actions for this agent (SEC-005); None: the deployment's default."""

    @property
    def egress_host(self) -> str:
        """The only host the gateway calls for this agent (SEC-003)."""
        return urlsplit(self.endpoint).netloc


@dataclass(frozen=True, slots=True)
class CallerManifest:
    name: str
    client_id_env: str
    agent: str | None = None
    """Alias of the registered agent this caller runs, when it is one: it may then pass on
    the delegation chain the gateway sent that agent (DLG-001)."""

    on_behalf_of: bool = False
    """The caller acts for signed-in users: only delegated tokens are accepted from it."""
    tools: frozenset[str] | None = None

    @property
    def delegated_agent(self) -> bool:
        """An agent that calls on for its user. It only continues a task: every call needs the
        chain and the grant it was sent, and it can never start one (ADR 0016)."""
        return self.agent is not None and self.on_behalf_of

    def client_id(self) -> str | None:
        return os.environ.get(self.client_id_env) or None


@dataclass(frozen=True, slots=True)
class Suspensions:
    """Active kill-switch entries (REG-007): runtime state, not part of the manifests."""

    agents: frozenset[str] = field(default_factory=frozenset[str])
    callers: frozenset[str] = field(default_factory=frozenset[str])


@dataclass(frozen=True, slots=True)
class CardSkill:
    id: str
    name: str
    description: str
    tags: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CardEntry:
    """What is known about an agent's card (REG-009). ``verified``: checked against this
    manifest, so the agent may be listed. ``blocked``: the agent serves something else than
    the approved card; no discovery and no calls until it serves the approved one."""

    status: Literal["verified", "blocked"]
    reason: str | None = None
    description: str = ""
    skills: tuple[CardSkill, ...] = ()


@dataclass(frozen=True, slots=True)
class Registry:
    agents: dict[str, AgentManifest]
    callers: dict[str, CallerManifest]
    suspended: Suspensions = field(default_factory=Suspensions)
    cards: Mapping[str, CardEntry] = field(default_factory=dict[str, CardEntry])
    """Runtime state like ``suspended``. An agent without an entry was not checked yet: it is
    not listed, and a call checks its card first as always."""
    tasks: Mapping[str, TaskPolicy] = field(default_factory=dict[str, TaskPolicy])
    """Task Authorization Policy by task type (ADR 0016)."""

    def with_suspensions(self, suspended: Suspensions) -> Registry:
        """The registry as enforced: a suspended agent is in state ``suspended`` and a
        suspended caller is in no allow-list, so every policy decision point refuses them
        even without the gateway's own check (defence in depth)."""
        agents = {
            alias: replace(
                a,
                state="suspended" if alias in suspended.agents else a.state,
                allowed_callers=a.allowed_callers - suspended.callers,
            )
            for alias, a in self.agents.items()
        }
        return replace(self, agents=agents, suspended=suspended)

    def callers_by_client_id(self) -> dict[str, str]:
        """``{client_id: caller name}`` for callers whose client ID is configured."""
        out: dict[str, str] = {}
        for c in self.callers.values():
            cid = c.client_id()
            if cid:
                out[cid] = c.name
        return out


def _load_yaml(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ManifestError(f"{path.name}: not a mapping")
    return cast(dict[str, Any], data)


def _validate(source: str, data: dict[str, Any], schema: dict[str, Any]) -> None:
    try:
        jsonschema.validate(data, schema)
    except jsonschema.ValidationError as e:
        loc = "/".join(str(p) for p in e.absolute_path) or "(root)"
        raise ManifestError(f"{source}: {loc}: {e.message}") from None


def parse_agent(source: str, data: dict[str, Any]) -> AgentManifest:
    _validate(source, data, AGENT_SCHEMA)
    if urlsplit(data["card_url"]).netloc != urlsplit(data["endpoint"]).netloc:
        raise ManifestError(f"{source}: card_url and endpoint must use the same host (SEC-003)")
    cred = cast(dict[str, str], data.get("credential") or {"type": "none"})
    rule = cast(dict[str, Any] | None, data.get("protected"))
    try:
        card_keys = tuple(CardKey.parse(json.dumps(k)) for k in data.get("card_keys", []))
    except CardKeyError as e:
        raise ManifestError(f"{source}: card_keys: {e}") from None
    if len({k.kid for k in card_keys}) != len(card_keys):
        raise ManifestError(f"{source}: card_keys: every kid must be different")
    limits = cast(dict[str, Any] | None, data.get("delegation"))
    if limits is not None and cred["type"] != "obo":
        raise ManifestError(f"{source}: delegation needs credential type obo")
    if data.get("requires_grant") and limits is None:
        raise ManifestError(f"{source}: requires_grant needs a delegation block")
    if data.get("protected") and cred["type"] == "obo":
        raise ManifestError(f"{source}: a protected agent cannot use credential type obo yet")
    return AgentManifest(
        alias=data["alias"],
        name=data["name"],
        owner=data["owner"],
        state=data["state"],
        endpoint=data["endpoint"],
        card_url=data["card_url"],
        card_sha256=data["card_sha256"],
        allowed_callers=frozenset(data.get("allowed_callers", [])),
        allowed_roles=frozenset(data.get("allowed_roles", [])),
        credential=Credential(
            type=cred["type"],  # type: ignore[arg-type]
            env=cred.get("env"),
            scope=cred.get("scope"),
        ),
        user_roles=frozenset(data.get("user_roles", [])),
        delegation=DelegationRule(
            limits["audience"], limits["actor_env"], frozenset(limits["tools"])
        )
        if limits is not None
        else None,
        requires_grant=data.get("requires_grant", False),
        protected=Protected(
            action=rule["action"],
            audience=rule["audience"],
            max_amount_minor=rule["max_amount_minor"],
            currencies=frozenset(rule["currencies"]),
        )
        if rule is not None
        else None,
        card_keys=card_keys,
        dlp_request=data.get("dlp", {}).get("request"),
        dlp_response=data.get("dlp", {}).get("response"),
    )


def parse_caller(source: str, data: dict[str, Any]) -> CallerManifest:
    _validate(source, data, CALLER_SCHEMA)
    return CallerManifest(
        name=data["name"],
        client_id_env=data["client_id_env"],
        agent=data.get("agent"),
        on_behalf_of=data.get("on_behalf_of", False),
        tools=frozenset(data["tools"]) if "tools" in data else None,
    )


@dataclass(frozen=True, slots=True)
class Documents:
    """Raw manifest documents, keyed by alias (agents) and name (callers)."""

    agents: dict[str, dict[str, Any]]
    callers: dict[str, dict[str, Any]]
    tasks: dict[str, dict[str, Any]] = field(default_factory=dict[str, dict[str, Any]])
    """Task policies, keyed by task type (ADR 0016)."""


def read_documents(root: Path) -> Documents:
    """Read ``agents/*.yaml`` and ``callers/*.yaml``; the file name must match the key."""
    callers: dict[str, dict[str, Any]] = {}
    for path in sorted((root / "callers").glob("*.yaml")):
        data = _load_yaml(path)
        _validate(path.name, data, CALLER_SCHEMA)
        if path.stem != data["name"]:
            raise ManifestError(f"{path.name}: file name must be <name>.yaml")
        callers[data["name"]] = data
    agents: dict[str, dict[str, Any]] = {}
    for path in sorted((root / "agents").glob("*.yaml")):
        data = _load_yaml(path)
        _validate(path.name, data, AGENT_SCHEMA)
        if path.stem != data["alias"]:
            raise ManifestError(f"{path.name}: file name must be <alias>.yaml")
        agents[data["alias"]] = data
    tasks: dict[str, dict[str, Any]] = {}
    for path in sorted((root / "tasks").glob("*.yaml")):
        data = _load_yaml(path)
        _validate(path.name, data, TASK_SCHEMA)
        if path.stem != data["task"]:
            raise ManifestError(f"{path.name}: file name must be <task>.yaml")
        tasks[data["task"]] = data
    return Documents(agents=agents, callers=callers, tasks=tasks)


def _build_task(
    name: str,
    data: dict[str, Any],
    agents: Mapping[str, AgentManifest],
    callers: Mapping[str, CallerManifest],
) -> TaskPolicy:
    """Checks a task policy against the manifests it refers to: a path or tool the manifests do
    not allow is an error in review, not a surprise at run time."""
    source = f"tasks/{name}"
    _validate(source, data, TASK_SCHEMA)
    try:
        policy = parse_task(source, data, json.dumps(data, sort_keys=True, separators=(",", ":")))
    except TaskPolicyError as e:
        raise ManifestError(str(e)) from None
    for caller in sorted(policy.initiators):
        manifest = callers.get(caller)
        if manifest is None:
            raise ManifestError(f"{source}: unknown initiator '{caller}'")
        if not manifest.on_behalf_of or manifest.agent is not None:
            raise ManifestError(
                f"{source}: initiator '{caller}' must act for users, not be an agent"
            )
        if caller in agents:
            raise ManifestError(f"{source}: '{caller}' names both a caller and an agent")
    runs = {c.agent: c.name for c in callers.values() if c.delegated_agent}
    for edge in policy.edges:
        target = agents.get(edge.target)
        if target is None or not target.requires_grant:
            raise ManifestError(f"{source}: '{edge.target}' is not an agent with requires_grant")
        if edge.source in policy.initiators:
            caller = edge.source
        elif edge.source in runs:
            caller = runs[edge.source]
        else:
            raise ManifestError(f"{source}: '{edge.source}' can neither start nor pass on a task")
        if target.state != "retired" and caller not in target.allowed_callers:
            raise ManifestError(f"{source}: agent '{edge.target}' does not allow '{caller}'")
    for tool in policy.tools:
        agent = agents.get(tool.agent)
        if agent is None or agent.delegation is None or tool.tool not in agent.delegation.tools:
            raise ManifestError(f"{source}: agent '{tool.agent}' has no tool '{tool.tool}'")
    return policy


def build_registry(docs: Documents) -> Registry:
    """Parse and cross-check documents (from files or from the registry database)."""
    callers = {name: parse_caller(f"callers/{name}", d) for name, d in docs.callers.items()}
    agents: dict[str, AgentManifest] = {}
    for alias, d in docs.agents.items():
        agent = parse_agent(f"agents/{alias}", d)
        unknown = agent.allowed_callers - callers.keys()
        if unknown:
            raise ManifestError(f"agents/{alias}: unknown callers {sorted(unknown)}")
        agents[alias] = agent
    for name, caller in callers.items():
        if caller.agent is not None and caller.agent not in agents:
            raise ManifestError(f"callers/{name}: unknown agent '{caller.agent}'")
    ran = [c.agent for c in callers.values() if c.delegated_agent]
    if len(set(ran)) != len(ran):
        raise ManifestError("callers: two callers act for users as the same agent")
    tasks = {name: _build_task(name, d, agents, callers) for name, d in docs.tasks.items()}
    return Registry(agents=agents, callers=callers, tasks=tasks)


def load_registry(root: Path) -> Registry:
    """Load and cross-check every manifest under ``root`` (``agents/``, ``callers/``,
    ``tasks/``)."""
    return build_registry(read_documents(root))
