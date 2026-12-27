"""Who is chatting. Entra sign-in (authorization code with PKCE, by MSAL) in the server.

The user's sign-in only opens the chat. It is never sent to the gateway or an agent: calls go out
under the orchestrator's own identity (IDN-003), so the gateway sees the application, not the user.
The app registration has no secret: it trusts the container's managed identity (federated
credential), whose token is the client assertion.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol, cast


@dataclass(frozen=True, slots=True)
class User:
    id: str
    name: str


class SignInError(Exception):
    pass


class SignIn(Protocol):
    async def begin(self, redirect_uri: str) -> tuple[str, str, dict[str, Any]]:
        """``(address to send the browser to, state, data to keep on the server)``"""
        ...

    async def finish(self, flow: dict[str, Any], query: dict[str, str]) -> User: ...


class EntraSignIn:
    def __init__(self, tenant_id: str, client_id: str, assertion: Callable[[], str]) -> None:
        self._tenant = tenant_id
        self._client_id = client_id
        self._assertion = assertion

    def _app(self) -> Any:
        import msal

        # One per sign-in: its token cache is dropped with it, so no user token is kept.
        return msal.ConfidentialClientApplication(
            self._client_id,
            authority=f"https://login.microsoftonline.com/{self._tenant}",
            client_credential={"client_assertion": self._assertion},
            exclude_scopes=["offline_access"],
        )

    async def begin(self, redirect_uri: str) -> tuple[str, str, dict[str, Any]]:
        def start() -> dict[str, Any]:
            return self._app().initiate_auth_code_flow(
                [], redirect_uri=redirect_uri, response_mode="query"
            )

        flow = await asyncio.to_thread(start)
        if "auth_uri" not in flow:
            raise SignInError("sign-in could not start")
        return str(flow["auth_uri"]), str(flow["state"]), flow

    async def finish(self, flow: dict[str, Any], query: dict[str, str]) -> User:
        def redeem() -> dict[str, Any]:
            # Checks state, PKCE and nonce, and the ID token's issuer, audience and expiry.
            return self._app().acquire_token_by_auth_code_flow(flow, query)

        try:
            result = await asyncio.to_thread(redeem)
        except (ValueError, RuntimeError) as exc:
            raise SignInError("sign-in was not valid") from exc
        return user_from_claims(result.get("id_token_claims"), self._tenant)


def user_from_claims(claims: object, tenant_id: str) -> User:
    c = cast(dict[str, Any], claims) if isinstance(claims, dict) else {}
    oid = c.get("oid")
    if not isinstance(oid, str) or not oid or c.get("tid") != tenant_id:
        raise SignInError("not a user of this tenant")
    return User(id=oid, name=str(c.get("name") or "Signed-in user"))


class LocalSignIn:
    """Development only, no real sign-in: the server refuses it unless it is on localhost."""

    async def begin(self, redirect_uri: str) -> tuple[str, str, dict[str, Any]]:
        import secrets

        state = secrets.token_urlsafe(16)
        return f"{redirect_uri}?state={state}", state, {}

    async def finish(self, flow: dict[str, Any], query: dict[str, str]) -> User:
        return User(id="local-user", name="Local user")
