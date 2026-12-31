"""Settings from the environment (``MODELGW_*``). Nothing deployment-specific is in ``src/``."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="MODELGW_", env_file=".env", extra="ignore")

    registry_dir: Path = Path("model-registry")
    allow_fixtures: bool = False
    """Accept made-up models. For tests and local runs only."""
    registry_release: int = Field(default=0, ge=0)
    """Commit time of the registry; an older one never replaces a newer one (ADR 0008)."""

    database_url: str | None = None
    database_entra_auth: bool = False
    azure_client_id: str | None = None
    """Client ID of the service's managed identity (Azure only)."""
