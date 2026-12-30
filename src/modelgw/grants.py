"""Is the grant of this request still valid? Only the A2A Gateway knows (ADR 0016, MGW-005).

Asked for every attempt and never cached: a revoked task stops here as fast as it stops tools.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol, cast

import httpx

from modelgw.errors import GatewayError

HEADERS = ("a2a-gateway-grant", "a2a-gateway-delegation")
REFUSALS = frozenset(
    {"grant_invalid", "grant_revoked", "grant_expired", "grant_suspended", "policy_changed"}
)


@dataclass(frozen=True, slots=True)
class Grant:
    id: str
    root_id: str
    task: str
    holder: str
    """The agent the A2A Gateway gave it to, by its name there."""
    user_id: str
    tenant_id: str


class GrantCheck(Protocol):
    async def status(self, value: str) -> Grant:
        """The grant, or ``GatewayError``: ``grant_refused`` or ``gateway_unavailable``."""
        ...


def refused(reason: str) -> GatewayError:
    return GatewayError("grant_refused", "The grant of this task is not valid.", reason=reason)


def unavailable(reason: str) -> GatewayError:
    return GatewayError("gateway_unavailable", "The grant cannot be checked.", reason=reason)


class A2AGateway:
    def __init__(
        self, client: httpx.AsyncClient, url: str, token: Callable[[], Awaitable[str]]
    ) -> None:
        self._client = client
        self._url = f"{url}/v1/grants/status"
        self._token = token

    async def status(self, value: str) -> Grant:
        try:
            headers = {"Authorization": f"Bearer {await self._token()}"}
            resp = await self._client.post(
                self._url, json={"grant": value}, headers=headers, timeout=5.0
            )
            body = resp.json()
        except Exception:  # no answer is never a yes
            raise unavailable("grant_check_failed") from None
        found = cast(dict[str, Any], body) if isinstance(body, dict) else {}
        if resp.status_code == 403 and found.get("error") in REFUSALS:
            raise refused(str(found["error"]))
        names = ("grant", "root_id", "task", "holder", "user_id", "tenant_id")
        values = [found.get(n) for n in names]
        if resp.status_code != 200 or not all(isinstance(v, str) and v for v in values):
            raise unavailable("grant_check_failed")
        return Grant(*cast(list[str], values))
