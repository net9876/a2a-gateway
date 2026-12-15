"""OPA REST client (AUZ-003). Port of MCP Gateway ``policy/opa.py`` without shadow mode.

Queries ``data.a2agw.authz.decision`` and pushes registry data to ``data.a2agw.registry``.
Fails closed: any error, timeout or malformed answer is a deny with
``gateway.pdp_unavailable``. If OPA restarted and lost the pushed data, the client pushes
it again and retries once.
"""

from __future__ import annotations

import logging
from typing import Any, cast

import httpx

from a2agw.policy.pdp import Decision, deny_unavailable

log = logging.getLogger(__name__)

REGISTRY_NOT_LOADED = "a2agw.registry_not_loaded"


class OpaPolicy:
    def __init__(
        self, base_url: str, *, timeout: float = 2.0, client: httpx.AsyncClient | None = None
    ) -> None:
        self._base = base_url.rstrip("/")
        self._client = client or httpx.AsyncClient(timeout=timeout)
        self._data: dict[str, Any] | None = None

    async def load_data(self, data: dict[str, Any]) -> None:
        self._data = data
        try:
            await self._push()
        except httpx.HTTPError as exc:
            # Not fatal at startup: decide() pushes again and denies until OPA has the data.
            log.warning("could not push registry data to OPA: %s", type(exc).__name__)

    async def _push(self) -> None:
        if self._data is None:
            return
        resp = await self._client.put(f"{self._base}/v1/data/a2agw/registry", json=self._data)
        resp.raise_for_status()

    async def _query(self, request: dict[str, Any]) -> Any:
        resp = await self._client.post(
            f"{self._base}/v1/data/a2agw/authz/decision", json={"input": request}
        )
        resp.raise_for_status()
        return cast(dict[str, Any], resp.json()).get("result")

    async def decide(self, request: dict[str, Any]) -> Decision:
        try:
            result = await self._query(request)
            if result is None or (
                isinstance(result, dict)
                and cast(dict[str, Any], result).get("policy_id") == REGISTRY_NOT_LOADED
            ):
                await self._push()
                result = await self._query(request)
        except Exception as exc:
            log.warning("OPA decision failed: %s", type(exc).__name__)
            return deny_unavailable("policy decision point unavailable")
        return Decision.from_doc(result)

    async def aclose(self) -> None:
        await self._client.aclose()
