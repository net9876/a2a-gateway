"""The agents' own tests, with their model calls going through the Model Gateway (MGW-006).

``A2AGW_TEST_MODEL_GATEWAY=1`` puts the real service between an agent and the scripted model of its
test. Nothing else changes: what holds without the gateway must hold with it.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import httpx
import httpx2
import pytest
import yaml

from modelgw.app import create_app
from modelgw.config import Settings
from modelgw.providers.azure_openai import AzureOpenAI
from modelgw.registry.manifests import read_documents
from tests.conftest import ISSUER, Keys

ROOT = Path(__file__).resolve().parents[1]
AUDIENCE = "api://modelgw-test"
CLIENT = "agent-under-test"
PURPOSES = ["agent-selection", "chat-summary", "payment-analysis"]


def agents_registry(root: Path) -> Path:
    """The sample registry, open for what the agents of this repository do."""
    docs = copy.deepcopy(read_documents(ROOT / "model-registry"))
    caller: Any = docs.items["callers"]["demo-agent"]
    caller["purposes"] = PURPOSES
    caller["limits"] = {"requests_per_minute": 10_000, "concurrent": 100}
    small: Any = docs.items["deployments"]["fixture-small"]
    small["purposes"] = PURPOSES
    small["quota"] = {"tokens_per_minute": 10**8, "requests_per_minute": 10**6}
    for kind, group in docs.items.items():
        (root / kind).mkdir(parents=True, exist_ok=True)
        for name, doc in group.items():
            (root / kind / f"{name}.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    (root / "policy.yaml").write_text(yaml.safe_dump(docs.policy), encoding="utf-8")
    return root


def service(root: Path, keys: Keys, provider: Any, **parts: Any) -> Any:
    """The Model Gateway in front of ``provider``, which answers ``httpx2`` requests."""

    async def forward(request: httpx.Request) -> httpx.Response:
        asked = httpx2.Request(request.method, str(request.url), content=request.content)
        answer = await provider(asked)
        content = answer.content
        if answer.status_code == 200:  # as Azure does, it names the model
            content = json.dumps({**answer.json(), "model": "fixture-small-1"}).encode()
        return httpx.Response(answer.status_code, content=content)

    async def token() -> str:
        return "service-token"

    async def jwks() -> dict[str, Any]:
        return keys.jwks

    upstream = httpx.AsyncClient(transport=httpx.MockTransport(forward))
    return create_app(
        Settings(
            registry_dir=root,
            allow_fixtures=True,
            issuer=ISSUER,
            audiences=[AUDIENCE],
            endpoints={"local-azure-openai": "https://m.test", "local-bedrock": "https://b.test"},
            registry_refresh_seconds=3600,
        ),
        jwks=jwks,
        adapters={"azure-openai": AzureOpenAI(upstream, token)},
        **parts,
    )


def put_between(patch: pytest.MonkeyPatch, root: Path, keys: Keys) -> list[str]:
    """Every agent built from now on asks the service. Returns the purposes of its calls."""
    from agent_models import Models
    from openai import AsyncOpenAI

    patch.setenv("MODELGW_CALLER_DEMO_AGENT_CLIENT_ID", CLIENT)
    registry = agents_registry(root)
    build, seen = Models.__init__, list[str]()

    def init(self: Any, client: Any, model: str, **options: Any) -> None:
        if not isinstance(client, AsyncOpenAI) or options.get("budget") or options.get("gateway"):
            build(self, client, model, **options)
            return
        scripted = client._client  # pyright: ignore[reportPrivateUsage]
        app = service(registry, keys, scripted.send, audit=lambda e: seen.append(str(e.purpose)))
        between = client.with_options(
            base_url="http://mgw.test/v1",
            api_key=keys.token(CLIENT, aud=AUDIENCE),
            max_retries=0,
            http_client=httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app)),
        )
        build(self, between, "standard", **{**options, "gateway": True})

    patch.setattr(Models, "__init__", init)
    return seen
