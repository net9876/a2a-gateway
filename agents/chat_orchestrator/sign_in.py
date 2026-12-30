"""Who is chatting. Entra sign-in (authorization code with PKCE, by MSAL) in the server.

By default the sign-in only opens the chat, and calls go out under the orchestrator's own identity.
With ``scope`` (ADR 0015) the sign-in also gets a token for the A2A Gateway, for this user. It stays
in the server, in that user's session, is sent to the gateway only and is never replaced by the
orchestrator's own token.

With ``model_scope`` (ADR 0018) there is a second token, for the Model Gateway. Entra gives one
sign-in a token for one API, so a refresh token is asked for, used once for the second API right
away, and dropped with the MSAL application. It is never stored.

The app registration has no secret: it trusts the container's managed identity (federated
credential), whose token is the client assertion.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any, Protocol, cast


@dataclass(frozen=True, slots=True)
class User:
    id: str
    name: str
    token: str | None = field(default=None, repr=False)
    """The user's token for the A2A Gateway, when calls go out for the user."""
    token_seconds: float | None = None
    model_token: str | None = field(default=None, repr=False)
    """The user's token for the Model Gateway (ADR 0018)."""


class SignInError(Exception):
    pass


class SignIn(Protocol):
    async def begin(self, redirect_uri: str) -> tuple[str, str, dict[str, Any]]:
        """``(address to send the browser to, state, data to keep on the server)``"""
        ...

    async def finish(self, flow: dict[str, Any], query: dict[str, str]) -> User: ...


class EntraSignIn:
    def __init__(
        self,
        tenant_id: str,
        client_id: str,
        assertion: Callable[[], str],
        scope: str | None = None,
        model_scope: str | None = None,
    ) -> None:
        if model_scope and not scope:
            raise ValueError("a model token for the user needs a gateway token for the user")
        self._model_scope = model_scope
        self._tenant = tenant_id
        self._client_id = client_id
        self._assertion = assertion
        self._scope = scope

    def _app(self) -> Any:
        import msal

        # One per sign-in: its token cache is dropped with it, so no user token is kept.
        return msal.ConfidentialClientApplication(
            self._client_id,
            authority=f"https://login.microsoftonline.com/{self._tenant}",
            client_credential={"client_assertion": self._assertion},
            exclude_scopes=[] if self._model_scope else ["offline_access"],
        )

    async def begin(self, redirect_uri: str) -> tuple[str, str, dict[str, Any]]:
        def start() -> dict[str, Any]:
            return self._app().initiate_auth_code_flow(
                [self._scope] if self._scope else [],
                redirect_uri=redirect_uri,
                response_mode="query",
            )

        flow = await asyncio.to_thread(start)
        if "auth_uri" not in flow:
            raise SignInError("sign-in could not start")
        return str(flow["auth_uri"]), str(flow["state"]), flow

    async def finish(self, flow: dict[str, Any], query: dict[str, str]) -> User:
        def redeem() -> tuple[dict[str, Any], dict[str, Any]]:
            app = self._app()
            # Checks state, PKCE and nonce, and the ID token's issuer, audience and expiry.
            first = app.acquire_token_by_auth_code_flow(flow, query)
            if self._model_scope is None or "access_token" not in first:
                return first, {}
            # A new cache per sign-in: the only account in it is the one that just signed in.
            (account,) = app.get_accounts()
            return first, app.acquire_token_silent([self._model_scope], account=account) or {}

        try:
            result, model = await asyncio.to_thread(redeem)
        except (ValueError, RuntimeError) as exc:
            raise SignInError("sign-in was not valid") from exc
        user = user_from_claims(result.get("id_token_claims"), self._tenant)
        if self._scope is None:
            return user
        token, seconds = result.get("access_token"), result.get("expires_in")
        if not isinstance(token, str) or not token or not isinstance(seconds, int | float):
            raise SignInError("no token for the gateway")
        if self._model_scope is None:
            return replace(user, token=token, token_seconds=float(seconds))
        model_token, model_seconds = model.get("access_token"), model.get("expires_in")
        if (
            not isinstance(model_token, str)
            or not model_token
            or not isinstance(model_seconds, int | float)
        ):
            raise SignInError("no token for the model gateway")
        # The session ends with whichever token ends first.
        return replace(
            user,
            token=token,
            token_seconds=float(min(seconds, model_seconds)),
            model_token=model_token,
        )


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
