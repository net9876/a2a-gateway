"""Compare the registry with what Azure lists (MGW-014). Reports only, changes nothing.

It asks the management API with an operator's own sign-in. The service itself has no such access.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

import httpx

from modelgw.registry.manifests import Deployment, ModelRegistry

ARM = "https://management.azure.com"
API_VERSION = "2025-06-01"


@dataclass(frozen=True, slots=True)
class Finding:
    level: Literal["differs", "warning"]
    deployment: str
    text: str


def processing_of(sku: str, region: str) -> str | None:
    """Where a deployment type processes data; None for a type we do not know."""
    if sku.startswith("Global"):
        return "global"
    if sku.startswith("DataZone"):
        return "us" if region.rstrip("0123456789").endswith("us") else "eu"
    return "region" if sku in ("Standard", "ProvisionedManaged") else None


def _one(d: Deployment, live: Mapping[str, Any]) -> Iterable[Finding]:
    props, sku = live["properties"], live["sku"]
    pairs = [
        ("model", d.model.family, props["model"]["name"]),
        ("version", d.model.version, props["model"]["version"]),
        ("processing", d.processing, processing_of(sku["name"], d.region) or sku["name"]),
    ]
    for what, ours, theirs in pairs:
        if ours != theirs:
            yield Finding("differs", d.id, f"{what} is {theirs}, registered is {ours}")
    quota = int(sku.get("capacity") or 0) * 1000
    if quota < d.tokens_per_minute:
        text = f"quota is {quota} tokens per minute, registered is {d.tokens_per_minute}"
        yield Finding("differs", d.id, text)
    upgrade = props.get("versionUpgradeOption", "NoAutoUpgrade")
    if upgrade != "NoAutoUpgrade":
        yield Finding("warning", d.id, f"Azure may change the version by itself ({upgrade})")


def compare(
    registry: ModelRegistry, endpoint: str, listing: Iterable[Mapping[str, Any]]
) -> list[Finding]:
    live = {str(x["name"]): x for x in listing}
    out: list[Finding] = []
    ours = [d for d in registry.deployments.values() if d.endpoint == endpoint]
    for d in sorted(ours, key=lambda d: d.id):
        found = live.pop(d.provider_deployment, None)
        if d.state == "retired":
            continue
        if found is None:
            out.append(Finding("differs", d.id, "does not exist at the provider"))
        else:
            out += _one(d, found)
    out += [Finding("warning", name, "is not in the registry") for name in sorted(live)]
    return out


def fetch(account: str, token: str, client: httpx.Client) -> list[dict[str, Any]]:
    """Deployments of an account, given its resource ID (``/subscriptions/…/accounts/…``)."""
    if not account.startswith("/subscriptions/") or "?" in account or "#" in account:
        raise ValueError("expected an Azure resource ID")
    url: str | None = f"{ARM}{account.rstrip('/')}/deployments?api-version={API_VERSION}"
    out: list[dict[str, Any]] = []
    while url:
        if not url.startswith(f"{ARM}/"):  # the token goes nowhere else
            raise ValueError("unexpected next page address")
        resp = client.get(url, headers={"Authorization": f"Bearer {token}"})
        resp.raise_for_status()
        page = resp.json()
        out += page["value"]
        url = page.get("nextLink")
    return out
