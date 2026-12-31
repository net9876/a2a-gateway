"""Settings from the environment (``MODELGW_*``). Nothing deployment-specific is in ``src/``."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="MODELGW_", env_file=".env", extra="ignore")

    registry_dir: Path = Path("model-registry")
    allow_fixtures: bool = False
    """Accept made-up models. For tests and local runs only."""
    registry_release: int = Field(default=0, ge=0)
    """Commit time of the registry; an older one never replaces a newer one (ADR 0008)."""

    # Identity (MGW-002): this service's own audience, never the A2A Gateway's.
    tenant_id: str | None = None
    audiences: list[str] = Field(default_factory=list)
    issuer: str | None = None
    jwks_url: str | None = None
    dev_jwks_file: Path | None = None
    user_scope: str = "Models.Access"
    admin_client_ids: list[str] = Field(default_factory=list)
    """Applications an administrator may sign in with; the role is ``Models.Admin``."""

    # Providers. A manifest names an endpoint; only this setting knows its address (MGW-001).
    endpoints: dict[str, str] = Field(default_factory=dict)
    """Endpoint name to base address, e.g. ``{"lab-foundry": "https://…"}``."""
    azure_scope: str = "https://cognitiveservices.azure.com/.default"

    # The A2A Gateway knows whether a grant is still valid (MGW-005). Without this address a
    # request that carries a grant is refused.
    grants_url: str | None = None
    grants_scope: str | None = None
    """The A2A Gateway's audience with ``/.default``."""

    tokenizer_dir: Path | None = None
    """Encoding files from ``modelgw tokenizers``. Without them requests are counted in bytes."""

    max_request_bytes: int = Field(default=2_000_000, ge=1)
    dispatch_retention_days: int = Field(default=7, ge=1)
    """How long an ``Idempotency-Key`` is remembered."""

    circuit_failures: int = Field(default=3, ge=1)
    """Failures in a row until a deployment is left alone for ``circuit_seconds``."""
    circuit_seconds: float = Field(default=30, gt=0)

    # Unset: the registry comes from ``registry_dir`` and keys are kept in memory. One replica.
    database_url: str | None = None
    database_entra_auth: bool = False
    azure_client_id: str | None = None
    """Client ID of the service's managed identity (Azure only)."""
    database_migrate_on_start: bool = False
    registry_apply_on_start: bool = True
    """Apply ``registry_dir`` at start-up (a merged pull request is the approval)."""
    registry_refresh_seconds: float = Field(default=5.0, gt=0)

    @field_validator("endpoints")
    @classmethod
    def _https_only(cls, value: dict[str, str]) -> dict[str, str]:
        for name, url in value.items():
            parts = urlsplit(url)
            local = parts.hostname in ("localhost", "127.0.0.1")
            if parts.scheme != "https" and not (local and parts.scheme == "http"):
                raise ValueError(f"endpoint '{name}' must be https")
            if parts.username or parts.query or parts.fragment or not parts.hostname:
                raise ValueError(f"endpoint '{name}' must be a plain address")
        return {name: url.rstrip("/") for name, url in value.items()}

    @field_validator("grants_url")
    @classmethod
    def _https_gateway(cls, value: str | None) -> str | None:
        return cls._https_only({"grants_url": value})["grants_url"] if value else None

    def resolved_issuer(self) -> str:
        if self.issuer:
            return self.issuer
        if self.tenant_id:
            return f"https://login.microsoftonline.com/{self.tenant_id}/v2.0"
        raise ValueError("set MODELGW_TENANT_ID, or MODELGW_ISSUER with MODELGW_DEV_JWKS_FILE")

    def resolved_jwks_url(self) -> str | None:
        if self.jwks_url or not self.tenant_id:
            return self.jwks_url
        return f"https://login.microsoftonline.com/{self.tenant_id}/discovery/v2.0/keys"
