"""Gateway settings from the environment (``A2AGW_*``). Nothing deployment-specific lives in
``src/`` (NFR-PORT-001): tenant, audiences, URLs and paths are all configuration."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from a2agw.dataplane.limits import Rate


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="A2AGW_", env_file=".env", extra="ignore")

    public_url: str = "http://127.0.0.1:8080"
    """Base URL callers use to reach the gateway; agent cards point at ``<public_url>/agents/<alias>``."""
    registry_dir: Path = Path("registry")

    # Identity (IDN-001, IDN-005). Either an Entra tenant, or a dev issuer with a local JWKS file.
    tenant_id: str | None = None
    audiences: list[str] = Field(default_factory=list)
    issuer: str | None = None
    jwks_url: str | None = None
    dev_jwks_file: Path | None = None
    user_scope: str = "A2A.Access"
    user_client_ids: list[str] = Field(default_factory=list)

    # The user's identity on calls to agents with credential type obo (ADR 0015).
    obo_client_id: str | None = None
    """The gateway's app registration for on-behalf-of exchanges; it trusts the managed
    identity ``azure_client_id``. Unset: agents with credential type obo are unavailable."""
    obo_audiences: dict[str, str] = Field(default_factory=dict)
    """API named in a manifest's ``credential.scope`` to its application ID URI in the tenant,
    e.g. ``{"api://a2agw-payment-hold-user": "api://<client ID>"}``. Unlisted: as written."""
    delegation_key: SecretStr | None = None
    """Ed25519 private key (base64url of the 32-byte seed) for ``A2A-Gateway-Delegation``.
    Its public key goes to the MCP gateway: ``a2agw delegation-key public``."""
    delegation_key_id: str = "a2agw-1"
    delegation_issuer: str | None = None
    """``iss`` of the assertions; default: ``public_url``."""

    # Policy (AUZ-003). Unset: in-process allow-list with the same rules.
    opa_url: str | None = None

    # Ownership store (TSK-004). Unset: in memory, single replica only.
    database_url: str | None = None
    database_entra_auth: bool = False
    """Sign in to Azure PostgreSQL with an Entra token (the URL names the principal)."""
    azure_client_id: str | None = None
    """Client ID of the user-assigned managed identity for Entra sign-in (Azure only)."""
    task_retention_days: int = 30
    # Registry in the database (REG-007); used when database_url is set.
    database_migrate_on_start: bool = False
    """Run the Alembic migrations at start-up (the Azure lab; elsewhere ``a2agw db upgrade``)."""
    registry_apply_on_start: bool = True
    """Apply ``registry_dir`` to the database at start-up (a merged PR is the approval)."""
    registry_release: int = Field(default=0, ge=0)
    """Order of the registry in this image: the commit time, set by the image build. A lower
    release than the database has seen is not applied (ADR 0008)."""
    registry_refresh_seconds: float = Field(default=10.0, gt=0)
    # Audit hash chain (AUD-002); needs database_url.
    audit_chain: bool = True
    audit_chain_flush_seconds: float = Field(default=1.0, gt=0)
    audit_chain_batch: int = Field(default=500, ge=1, le=10000)
    audit_chain_max_pending: int = Field(default=100_000, ge=1)
    audit_export_dir: str | None = None

    # Request limits and downstream timeouts (PROTO-005)
    max_request_bytes: int = Field(default=1024 * 1024, ge=1024)
    """Largest JSON-RPC request body accepted; larger answers 413."""
    request_timeout_seconds: float = Field(default=60.0, gt=0)
    """Deadline for one non-streaming downstream call, connect included."""
    connect_timeout_seconds: float = Field(default=5.0, gt=0)
    stream_idle_seconds: float = Field(default=300.0, gt=0)
    """Longest gap between two events of a downstream stream."""
    card_ttl_seconds: float = 300.0

    # Verified cards for discovery, checked in the background (REG-009, ADR 0014)
    card_check_enabled: bool = True
    """Off: this process checks nothing on its own; run ``a2agw cards check`` on a schedule."""
    card_revalidate_seconds: float = Field(default=3600.0, ge=0)
    """Between two background checks of a verified card. Each one wakes an agent that scales to
    zero. 0: only new, blocked and unreachable agents are checked."""
    card_check_timeout_seconds: float = Field(default=30.0, gt=0)
    card_check_concurrency: int = Field(default=4, ge=1, le=64)
    card_check_poll_seconds: float = Field(default=10.0, gt=0)
    """How often a replica looks for agents that are due."""
    card_retry_min_seconds: float = Field(default=30.0, gt=0)
    card_retry_max_seconds: float = Field(default=900.0, gt=0)
    """Wait after a failed check: doubles from the first value up to the second."""

    # Data loss prevention: secrets and card numbers (SEC-005, ADR 0012). A manifest may set
    # other actions for its agent (``dlp:``).
    dlp_request_action: Literal["block", "log", "off"] = "block"
    """``block`` refuses the call before the agent sees it."""
    dlp_response_action: Literal["block", "redact", "log", "off"] = "redact"
    """``redact`` replaces each match with ``[REDACTED:<rule>]``."""

    # Delegation chain (DLG-001, ADR 0003)
    chain_keys: list[SecretStr] = Field(default_factory=list[SecretStr])
    """HMAC keys for ``A2A-Gateway-Chain``, at least 32 bytes each; the first signs. Every
    replica needs the same keys. Unset: a random key per process (one replica only)."""
    chain_ttl_seconds: float = Field(default=3600.0, gt=0)
    """Lifetime of a delegation chain, counted from its root call."""
    max_delegation_depth: int = Field(default=4, ge=1, le=32)
    """Most aliases on one delegation path, the originating agent included."""

    # Protected operations (GRT-002, ADR 0009). Without both files every call to an agent with a
    # `protected` section is refused; other agents are not affected.
    grant_trust_file: Path | None = None
    """JSON ``{role: {issuer: [Ed25519 public key]}}``: approval issuers and agents."""
    decision_key_file: Path | None = None
    """Ed25519 private key (PEM) the gateway signs its decisions with."""

    # Traffic control (BUD-001, BUD-002, DLG-002). Counted in the database when
    # database_url is set (shared by replicas), else in memory (one replica only).
    # An empty value turns that limit off.
    caller_rate: str | None = "120/min"
    """Calls per caller (one agent, or one user through one app), to all agents."""
    caller_concurrency: int | None = Field(default=32, ge=1)
    agent_rate: str | None = "600/min"
    """Calls to one agent, all callers together (protects the agent)."""
    agent_concurrency: int | None = Field(default=64, ge=1)
    root_call_budget: int | None = Field(default=256, ge=1)
    """Calls one delegation root may cause in total, itself included."""
    root_fanout: int | None = Field(default=16, ge=1)
    """Child calls of one root in flight at once (DLG-002)."""
    admission_lease_seconds: float = Field(default=900.0, gt=0)
    """A concurrency slot is freed after this long if its replica died mid-call."""

    @field_validator("caller_rate", "agent_rate", mode="before")
    @classmethod
    def _rate(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        Rate.parse(str(value))  # raises with a readable message
        return value

    @field_validator(
        "caller_concurrency", "agent_concurrency", "root_call_budget", "root_fanout", mode="before"
    )
    @classmethod
    def _optional_int(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    def resolved_issuer(self) -> str:
        if self.issuer:
            return self.issuer
        if self.tenant_id:
            return f"https://login.microsoftonline.com/{self.tenant_id}/v2.0"
        raise ValueError("set A2AGW_TENANT_ID, or A2AGW_ISSUER with A2AGW_DEV_JWKS_FILE")

    def resolved_jwks_url(self) -> str | None:
        if self.jwks_url:
            return self.jwks_url
        if self.tenant_id and not self.dev_jwks_file:
            return f"https://login.microsoftonline.com/{self.tenant_id}/discovery/v2.0/keys"
        return None
