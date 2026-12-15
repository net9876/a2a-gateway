"""Registry manifests: YAML files under ``registry/agents`` and ``registry/callers`` (REG-001).

Client IDs are never written in manifests; a caller names the environment variable that
holds its client ID (``client_id_env``), so the repository stays publish-safe (NFR-PUB-001).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlsplit

import jsonschema
import yaml

AgentState = Literal["pending", "approved", "suspended", "retired"]

_NAME = r"^[a-z0-9][a-z0-9-]{1,39}$"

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
        "credential": {
            "oneOf": [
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
    },
}


class ManifestError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Credential:
    type: Literal["none", "bearer_env"]
    env: str | None = None

    def bearer(self) -> str | None:
        """Downstream credential value; never logged (IDN-003/004)."""
        if self.type == "bearer_env" and self.env:
            value = os.environ.get(self.env)
            if not value:
                raise ManifestError(f"credential environment variable {self.env} is not set")
            return value
        return None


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

    @property
    def egress_host(self) -> str:
        """The only host the gateway calls for this agent (SEC-003)."""
        return urlsplit(self.endpoint).netloc


@dataclass(frozen=True, slots=True)
class CallerManifest:
    name: str
    client_id_env: str

    def client_id(self) -> str | None:
        return os.environ.get(self.client_id_env) or None


@dataclass(frozen=True, slots=True)
class Registry:
    agents: dict[str, AgentManifest]
    callers: dict[str, CallerManifest]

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


def _validate(path: Path, data: dict[str, Any], schema: dict[str, Any]) -> None:
    try:
        jsonschema.validate(data, schema)
    except jsonschema.ValidationError as e:
        loc = "/".join(str(p) for p in e.absolute_path) or "(root)"
        raise ManifestError(f"{path.name}: {loc}: {e.message}") from None


def parse_agent(path: Path, data: dict[str, Any]) -> AgentManifest:
    _validate(path, data, AGENT_SCHEMA)
    if path.stem != data["alias"]:
        raise ManifestError(f"{path.name}: file name must be <alias>.yaml")
    if urlsplit(data["card_url"]).netloc != urlsplit(data["endpoint"]).netloc:
        raise ManifestError(f"{path.name}: card_url and endpoint must use the same host (SEC-003)")
    cred = cast(dict[str, str], data.get("credential") or {"type": "none"})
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
        credential=Credential(type=cred["type"], env=cred.get("env")),  # type: ignore[arg-type]
    )


def load_registry(root: Path) -> Registry:
    """Load and cross-check every manifest under ``root`` (``agents/``, ``callers/``)."""
    callers: dict[str, CallerManifest] = {}
    for path in sorted((root / "callers").glob("*.yaml")):
        data = _load_yaml(path)
        _validate(path, data, CALLER_SCHEMA)
        if path.stem != data["name"]:
            raise ManifestError(f"{path.name}: file name must be <name>.yaml")
        callers[data["name"]] = CallerManifest(
            name=data["name"], client_id_env=data["client_id_env"]
        )

    agents: dict[str, AgentManifest] = {}
    for path in sorted((root / "agents").glob("*.yaml")):
        agent = parse_agent(path, _load_yaml(path))
        unknown = agent.allowed_callers - callers.keys()
        if unknown:
            raise ManifestError(f"{path.name}: unknown callers {sorted(unknown)}")
        agents[agent.alias] = agent
    return Registry(agents=agents, callers=callers)
