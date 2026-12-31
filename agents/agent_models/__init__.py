"""Where an agent's model calls go: to a model endpoint, or to the Model Gateway (ADR 0018).

``MODEL_GATEWAY_URL`` decides. With it the agent names a profile, not a deployment, and it must not
know a model endpoint as well: there is no way around the gateway (MGW-006). Money is reserved by
the gateway, so nothing is reserved here (MGW-025). Only the images with a model have ``openai``.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from agent_context.budget import Budget, BudgetExceeded
from agent_context.builder import ContextOverflow
from openai import APIStatusError, AsyncOpenAI, DefaultAsyncHttpxClient
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

DIRECT = ("MODEL_ENDPOINT", "MODEL_DEPLOYMENT", "MODEL_API_KEY")
GATEWAY_SECONDS = 35.0
"""A little more than the profile's deadline, so that the gateway gives up first and says why.
``MODEL_GATEWAY_SECONDS`` adds the time a gateway needs that has scaled to zero."""

Token = Callable[[], Awaitable[str]]


@dataclass(frozen=True, slots=True)
class ModelGateway:
    url: str
    scope: str
    """Of the Model Gateway: ``/.default`` for the agent itself, a named one for a user."""
    profile: str
    seconds: float = GATEWAY_SECONDS

    def client(self, token: Token) -> AsyncOpenAI:
        """No retry: the gateway may have paid for a call whose answer got lost (MGW-023)."""
        return AsyncOpenAI(
            base_url=f"{self.url}/v1",
            api_key=token,
            timeout=self.seconds,
            max_retries=0,
            http_client=DefaultAsyncHttpxClient(follow_redirects=False),
        )


def gateway_from(env: Mapping[str, str], *, for_user: bool) -> ModelGateway | None:
    """None without ``MODEL_GATEWAY_URL``. ``ValueError`` stops the agent at start."""
    url = env.get("MODEL_GATEWAY_URL", "").strip().rstrip("/")
    if not url:
        return None
    if direct := [n for n in DIRECT if env.get(n)]:
        raise ValueError(f"{', '.join(direct)}: not together with MODEL_GATEWAY_URL")
    parts = urlsplit(url)
    local = parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1")
    if not (parts.hostname and (parts.scheme == "https" or local)) or parts.query or parts.username:
        raise ValueError("MODEL_GATEWAY_URL must be a plain https address")
    scope = env["MODEL_GATEWAY_SCOPE"]
    if scope.endswith("/.default") == for_user:
        raise ValueError(
            "MODEL_GATEWAY_SCOPE must be a delegated scope: this agent works for a user"
            if for_user
            else "MODEL_GATEWAY_SCOPE must end in /.default: this agent works as itself"
        )
    seconds = float(env.get("MODEL_GATEWAY_SECONDS") or GATEWAY_SECONDS)
    if not GATEWAY_SECONDS <= seconds <= 120:
        raise ValueError(f"MODEL_GATEWAY_SECONDS must be from {GATEWAY_SECONDS:g} to 120")
    return ModelGateway(url, scope, env.get("MODEL_PROFILE") or "standard", seconds)


class Models:
    """The one way to ask a model. ``gateway``: ``model`` is a profile of the Model Gateway."""

    def __init__(
        self, client: AsyncOpenAI, model: str, *, gateway: bool = False, budget: Budget | None
    ) -> None:
        if gateway and budget is not None:
            raise ValueError("the Model Gateway reserves; a second budget would charge twice")
        self._client, self._model, self._gateway = client, model, gateway
        self._waking: asyncio.Task[None] | None = None

    def wake(self) -> None:
        """Start a gateway that has scaled to zero while the agent still waits for its tools, so
        the two starts overlap. Without a token and without content; a failure is not reported,
        the model call will find it. No effect without the gateway."""
        if self._gateway and (self._waking is None or self._waking.done()):
            self._waking = asyncio.create_task(self._wake())

    async def _wake(self) -> None:
        address = self._client.base_url.copy_with(path="/healthz")
        with contextlib.suppress(Exception):
            # The client's own connection, without its authentication.
            await self._client._client.get(address, timeout=120.0)  # pyright: ignore[reportPrivateUsage]

    async def complete(self, purpose: str, **request: Any) -> Any:
        """``purpose`` is one the caller is registered for. A refusal over money or length is
        raised as the same error as if it had been found here."""
        if self._gateway:
            headers = {"Idempotency-Key": uuid.uuid4().hex}
            TraceContextTextMapPropagator().inject(headers)
            request["extra_headers"] = headers
            request["extra_body"] = {"gateway": {"version": 1, "purpose": purpose}}
        try:
            return await self._client.chat.completions.create(model=self._model, **request)
        except APIStatusError as exc:
            if self._gateway and exc.code == "budget_exceeded":
                raise BudgetExceeded("refused by the Model Gateway") from exc
            if self._gateway and exc.code == "context_overflow":
                raise ContextOverflow("request") from exc
            raise
