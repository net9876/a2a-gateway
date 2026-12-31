"""One request: who asks, what may answer, one call, one audit line (ADR 0018, ADR 0020)."""

from __future__ import annotations

import base64
import logging
import re
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping
from contextlib import aclosing, asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from typing import Any, NoReturn, cast

import anyio

from a2agw.identity.principal import Principal
from a2agw.identity.tokens import AuthError, EntraTokenVerifier
from modelgw.audit import ModelEvent, Sink
from modelgw.contract import ChatRequest, Options, parse_chat, parse_embeddings, parse_json
from modelgw.errors import GatewayError
from modelgw.providers.base import Adapter, Answer, Piece, ProviderError, Usage
from modelgw.registry.manifests import Caller, Deployment, Kind, ModelRegistry, Profile
from modelgw.routing import Need, higher, select, usable_profile
from modelgw.state import State, dispatch_key

log = logging.getLogger(__name__)

ReadBody = Callable[[], Awaitable[bytes]]
Emit = Callable[[dict[str, Any]], Awaitable[None]]

GRANT_HEADERS = ("a2a-gateway-grant", "a2a-gateway-delegation")
_KEY = re.compile(r"[\x21-\x7e]{8,200}")
_TRACE = re.compile(r"[0-9a-f]{2}-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}")


@dataclass(frozen=True, slots=True)
class _Asked:
    registry: ModelRegistry
    caller: Caller
    key: str
    body: dict[str, Any]


@dataclass(frozen=True, slots=True)
class _Render:
    """Our answers in the shape of the contract."""

    options: Options
    profile: Profile
    event: ModelEvent

    def envelope(self, kind: str) -> dict[str, Any]:
        gateway: dict[str, Any] = {
            "version": 1,
            "decision_id": self.event.decision_id,
            "reasons": [self.profile.mode],
            "attempts": 1,
            "profile_version": self.profile.version,
            "policy_version": self.event.policy_version,
            "price_version": self.event.price_version,
        }
        if self.options.correlation_id:
            gateway["correlation_id"] = self.options.correlation_id
        return {
            "id": self.event.decision_id,
            "object": kind,
            "created": int(time.time()),
            "model": self.profile.id,
            "gateway": gateway,
        }

    def answer(self, answer: Answer) -> dict[str, Any]:
        out = self.envelope("chat.completion") | {"choices": [answer.choice]}
        return out | ({"usage": _usage(answer.usage)} if answer.usage else {})

    def piece(self, piece: Piece) -> dict[str, Any]:
        choice = {"index": 0, "delta": piece.delta or {}, "finish_reason": piece.finish_reason}
        out = self.envelope("chat.completion.chunk") | {"choices": [choice]}
        del out["gateway"]
        return out

    def last(self, usage: Usage | None) -> dict[str, Any]:
        """After the answer: usage and how it was decided."""
        nothing: list[Any] = []
        out = self.envelope("chat.completion.chunk") | {"choices": nothing}
        return out | ({"usage": _usage(usage)} if usage else {})


def _usage(u: Usage) -> dict[str, Any]:
    return {
        "prompt_tokens": u.input_tokens,
        "completion_tokens": u.output_tokens,
        "total_tokens": u.input_tokens + u.output_tokens,
        "prompt_tokens_details": {"cached_tokens": u.cached_input_tokens},
        "completion_tokens_details": {"reasoning_tokens": u.reasoning_tokens},
    }


def _dimensions(vector: object) -> int | None:
    if isinstance(vector, list):
        return len(cast(list[object], vector))
    try:
        return len(base64.b64decode(str(vector), validate=True)) // 4
    except ValueError:
        return None


def _today() -> date:
    return datetime.now(UTC).date()


class ModelService:
    def __init__(
        self,
        *,
        state: State,
        verifier: EntraTokenVerifier,
        adapters: Mapping[str, Adapter],
        endpoints: Mapping[str, str],
        audit: Sink,
        today: Callable[[], date] = _today,
    ) -> None:
        self.state = state
        self.verifier = verifier
        self._adapters = adapters
        self._endpoints = endpoints
        self._audit = audit
        self._today = today

    # --- who asks --------------------------------------------------------------------------

    async def authenticate(self, headers: Mapping[str, str]) -> Principal:
        scheme, _, token = headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise GatewayError("unauthorized", "A bearer token is required.", reason="no_token")
        try:
            return await self.verifier.verify(token.strip())
        except AuthError as exc:
            raise GatewayError(
                "unauthorized", "The token was not accepted.", reason=exc.failure.code
            ) from None

    def _registry(self) -> ModelRegistry:
        registry = self.state.registry
        if registry is None:
            raise GatewayError(
                "gateway_unavailable", "The registry is not available.", reason="no_registry"
            )
        return registry

    def _caller(self, registry: ModelRegistry, principal: Principal) -> Caller:
        caller = registry.callers.get(principal.caller or "")
        if caller is None:  # an administrator's sign-in may not call models
            raise GatewayError("unauthorized", "Unknown caller.", reason="unknown_caller")
        return caller

    # --- one request -----------------------------------------------------------------------

    async def chat(
        self, headers: Mapping[str, str], read: ReadBody, emit: Emit
    ) -> dict[str, Any] | None:
        """The answer, or None if it went to ``emit`` piece by piece."""
        return await self._audited("model.call", headers, read, emit, self._chat)

    async def embeddings(self, headers: Mapping[str, str], read: ReadBody) -> dict[str, Any]:
        async def never(_: dict[str, Any]) -> None:
            raise AssertionError("embeddings are not streamed")

        out = await self._audited("model.embed", headers, read, never, self._embed)
        assert out is not None
        return out

    async def _audited(
        self,
        name: str,
        headers: Mapping[str, str],
        read: ReadBody,
        emit: Emit,
        handle: Callable[[_Asked, Emit, ModelEvent], Awaitable[dict[str, Any] | None]],
    ) -> dict[str, Any] | None:
        """Exactly one audit event, whatever happens. An error raises ``GatewayError`` as long as
        nothing was sent; after that it is the stream's last piece."""
        started = time.monotonic()
        sent = False
        event = ModelEvent(name, "deny", f"mgw-{uuid.uuid4().hex}")
        if trace := _TRACE.fullmatch(headers.get("traceparent", "")):
            event.trace_id = trace[1]

        async def tracked(piece: dict[str, Any]) -> None:
            nonlocal sent
            sent = True
            await emit(piece)

        try:
            asked = await self._admit(headers, read, event)
            return await handle(asked, tracked, event)
        except GatewayError as exc:
            event.reason = exc.reason
            if sent or exc.status >= 500:
                event.decision = "error"
            exc.extra.setdefault("decision_id", event.decision_id)
            if not sent:
                raise
            await emit(exc.body())
            return None
        except BaseException as exc:
            event.decision = "error"
            gone = isinstance(exc, anyio.get_cancelled_exc_class())
            event.reason = "caller_gone" if gone else "internal"
            raise
        finally:
            event.duration_ms = round((time.monotonic() - started) * 1000, 1)
            self._audit(event)

    async def _admit(self, headers: Mapping[str, str], read: ReadBody, event: ModelEvent) -> _Asked:
        """What does not depend on the kind of request. The body is read once the caller is
        known."""
        principal = await self.authenticate(headers)
        event.of(principal)
        registry = self._registry()
        caller = self._caller(registry, principal)
        if any(h in headers for h in GRANT_HEADERS):
            # Never ignored: a revoked grant would look like a valid one (MGW-005).
            raise GatewayError(
                "gateway_unavailable",
                "Grants cannot be checked yet.",
                reason="grant_check_not_connected",
            )
        key = headers.get("idempotency-key", "")
        if not _KEY.fullmatch(key):
            raise GatewayError(
                "invalid_request",
                "Idempotency-Key is required: 8 to 200 visible characters.",
                field="Idempotency-Key",
            )
        return _Asked(registry, caller, dispatch_key(principal.key, key), parse_json(await read()))

    async def _chat(self, asked: _Asked, emit: Emit, event: ModelEvent) -> dict[str, Any] | None:
        request = parse_chat(asked.body)
        event.stream = request.stream or None
        profile = self._profile(asked, request.options, "generation", event)
        if request.stream and profile.mode == "cascade":
            raise GatewayError(
                "invalid_request",
                "This profile checks the whole answer first, so it cannot stream.",
                field="stream",
                reason="cascade_cannot_stream",
            )
        limit = self._output_limit(profile, request)
        need = self._need(asked, request.options, request.needs, event)
        deployment = self._choose(asked.registry, profile, need, event, request.forward)
        await self._once(asked, profile)
        adapter, address = self._target(deployment, event)
        render = _Render(request.options, profile, event)
        async with self._attempt(deployment, profile, request.options, event):
            if request.stream:
                pieces = adapter.stream(deployment, address, request.forward, limit)
                await self._stream(deployment, pieces, render, emit, event)
                return None
            answer = await adapter.chat(deployment, address, request.forward, limit)
        self._settle(deployment, answer.usage, event)
        await self._check_model(deployment, answer.model, event)
        event.decision, event.reason = "allow", profile.mode
        event.finish_reason = str(answer.choice["finish_reason"])
        return render.answer(answer)

    async def _stream(
        self,
        deployment: Deployment,
        pieces: AsyncIterator[Piece],
        render: _Render,
        emit: Emit,
        event: ModelEvent,
    ) -> None:
        """Nothing goes out before the model has named itself, and nothing is ever repeated."""
        named = False
        usage: Usage | None = None
        async with aclosing(cast(AsyncGenerator[Piece], pieces)):
            async for piece in pieces:
                if piece.usage is not None:
                    usage = piece.usage
                    self._settle(deployment, usage, event)
                if piece.model is not None:
                    await self._check_model(deployment, piece.model, event)
                    named = True
                if piece.delta is None and piece.finish_reason is None:
                    continue
                if not named:
                    await self._check_model(deployment, "", event)
                event.finish_reason = piece.finish_reason or event.finish_reason
                await emit(render.piece(piece))
        event.decision, event.reason = "allow", render.profile.mode
        await emit(render.last(usage))

    async def _embed(self, asked: _Asked, emit: Emit, event: ModelEvent) -> dict[str, Any]:
        request = parse_embeddings(asked.body)
        event.inputs = len(request.inputs)
        profile = self._profile(asked, request.options, "embedding", event)
        need = self._need(asked, request.options, frozenset(), event)
        deployment = self._choose(asked.registry, profile, need, event, {})
        await self._once(asked, profile)
        adapter, address = self._target(deployment, event)
        async with self._attempt(deployment, profile, request.options, event):
            made = await adapter.embed(deployment, address, request.inputs, request.encoding)
        usage = Usage(made.input_tokens, 0) if made.input_tokens is not None else None
        self._settle(deployment, usage, event)
        await self._check_model(deployment, made.model, event)
        if len(made.data) != len(request.inputs) or any(
            _dimensions(v) != deployment.model.dimensions for v in made.data
        ):  # vectors of another size would spoil an index without anybody noticing (MGW-015)
            await self._block(deployment, "vectors of another size", event)
        event.decision, event.reason = "allow", profile.mode
        out = _Render(request.options, profile, event).envelope("list")
        out["data"] = [
            {"object": "embedding", "index": i, "embedding": v} for i, v in enumerate(made.data)
        ]
        out["gateway"]["vector_space"] = profile.vector_space
        tokens = made.input_tokens or 0
        out["usage"] = {"prompt_tokens": tokens, "total_tokens": tokens}
        return out

    # --- the steps -------------------------------------------------------------------------

    def _profile(self, asked: _Asked, options: Options, kind: Kind, event: ModelEvent) -> Profile:
        event.correlation_id = options.correlation_id
        event.policy_version = asked.registry.policy_version
        profile = usable_profile(asked.registry, asked.caller, options.profile)
        if profile is None or profile.kind != kind:
            raise GatewayError("unknown_profile", "There is no such profile for this caller.")
        event.profile, event.profile_version = profile.id, profile.version
        return profile

    def _output_limit(self, profile: Profile, request: ChatRequest) -> int:
        ceiling = profile.max_output_tokens or 1
        limit = request.max_output_tokens or ceiling
        if limit > ceiling:
            raise GatewayError(
                "invalid_request",
                "More output than the profile allows.",
                field="max_completion_tokens",
                limit_tokens=ceiling,
                reason="output_limit",
            )
        return limit

    def _need(
        self, asked: _Asked, options: Options, capabilities: frozenset[str], event: ModelEvent
    ) -> Need:
        purpose = options.purpose
        if purpose is None and len(asked.caller.purposes) == 1:
            (purpose,) = asked.caller.purposes
        if purpose not in asked.caller.purposes:
            raise GatewayError(
                "invalid_request",
                "Name a purpose this caller is registered for.",
                field="gateway/purpose",
                reason="purpose_not_registered",
            )
        data_class = higher(asked.caller.data_class, options.data_class)
        event.purpose, event.data_class = purpose, data_class
        return Need(data_class, purpose, capabilities)

    def _connection(self, d: Deployment, body: dict[str, Any]) -> str | None:
        adapter = self._adapters.get(d.model.provider)
        if adapter is None or d.endpoint not in self._endpoints:
            return "not_connected"
        return None if adapter.supports(body) else "provider_cannot"

    def _choose(
        self,
        registry: ModelRegistry,
        profile: Profile,
        need: Need,
        event: ModelEvent,
        body: dict[str, Any],
    ) -> Deployment:
        if ("profile", profile.id) in registry.suspended:
            raise GatewayError(
                "no_eligible_deployment",
                "This profile is suspended.",
                reasons=["profile_suspended"],
                reason="profile_suspended",
            )
        eligible, refused = select(
            registry, profile, need, self._today(), lambda d: self._connection(d, body)
        )
        event.refused = refused or None
        if not eligible:
            raise GatewayError(
                "no_eligible_deployment",
                "No approved model may answer this request.",
                reasons=sorted({r for why in refused.values() for r in why}),
            )
        return eligible[0]

    async def _once(self, asked: _Asked, profile: Profile) -> None:
        """The last checks before something is sent."""
        if profile.budget_required:
            raise GatewayError(
                "gateway_unavailable",
                "This profile needs a budget, and no ledger is connected.",
                reason="ledger_not_connected",
            )
        try:
            fresh = await self.state.first_use(asked.key)
        except Exception:
            log.exception("used keys cannot be checked")
            raise GatewayError(
                "gateway_unavailable", "Try again later.", reason="state_unavailable"
            ) from None
        if not fresh:
            raise GatewayError(
                "already_dispatched",
                "This Idempotency-Key was used. Its answer was not kept.",
            )

    def _target(self, deployment: Deployment, event: ModelEvent) -> tuple[Adapter, str]:
        event.deployment, event.model = deployment.id, deployment.model.id
        event.price, event.price_version = deployment.price.id, deployment.price.version
        return self._adapters[deployment.model.provider], self._endpoints[deployment.endpoint]

    @asynccontextmanager
    async def _attempt(
        self, deployment: Deployment, profile: Profile, options: Options, event: ModelEvent
    ) -> AsyncGenerator[None]:
        """Around one provider call: its deadline and what its failure means."""
        # Until the provider says otherwise, also if we are cut off.
        event.billed = "unknown"
        seconds = float(profile.deadline_seconds)
        if options.deadline_ms is not None:
            seconds = min(seconds, options.deadline_ms / 1000)
        try:
            with anyio.fail_after(seconds):
                yield
        except TimeoutError:
            event.provider_error = "deadline"
            raise GatewayError("deadline_exceeded", "The model did not answer in time.") from None
        except ProviderError as exc:
            event.provider_error = exc.kind
            if event.usage is None:
                event.billed = exc.billed
            raise _to_caller(exc, deployment) from None

    def _settle(self, deployment: Deployment, u: Usage | None, event: ModelEvent) -> None:
        if u is None:
            return
        event.usage = asdict(u)
        event.cost_micro_usd = deployment.price.cost(
            u.input_tokens, u.output_tokens, u.cached_input_tokens, u.cache_write_tokens
        )
        event.billed = "yes"

    async def _check_model(self, deployment: Deployment, answered: str, event: ModelEvent) -> None:
        expected = self._adapters[deployment.model.provider].expects(deployment)
        if answered != expected:
            event.detail = {"expected": expected, "answered": answered[:128]}
            await self._block(deployment, f"answered as {answered[:128] or 'nobody'}", event)

    async def _block(self, deployment: Deployment, why: str, event: ModelEvent) -> NoReturn:
        event.provider_error = "model_mismatch"
        try:
            await self.state.block(deployment.id, why)
        except Exception:  # blocked on this replica; the refusal below stands either way
            log.exception("deployment %s could not be suspended for all replicas", deployment.id)
        raise GatewayError(
            "provider_unavailable",
            "Another model answered than the registered one.",
            reason="model_mismatch",
        )

    # --- what a caller may ask for -------------------------------------------------------------

    async def profiles(self, headers: Mapping[str, str]) -> dict[str, Any]:
        """Profiles of this caller with the limits of the smallest usable model (ADR 0020)."""
        principal = await self.authenticate(headers)
        registry = self._registry()
        caller = self._caller(registry, principal)
        data: list[dict[str, Any]] = []
        for profile in sorted(registry.profiles.values(), key=lambda p: p.id):
            if caller.id not in profile.callers:
                continue
            usable: dict[str, Deployment] = {}
            if ("profile", profile.id) not in registry.suspended:
                for purpose in caller.purposes:
                    need = Need(caller.data_class, purpose)
                    found, _ = select(
                        registry, profile, need, self._today(), lambda d: self._connection(d, {})
                    )
                    usable |= {d.id: d for d in found}
            entry: dict[str, Any] = {
                "id": profile.id,
                "object": "model",
                "kind": profile.kind,
                "version": profile.version,
                "available": bool(usable) and not profile.budget_required,
            }
            if usable:
                models = [d.model for d in usable.values()]
                output = profile.max_output_tokens or 0
                entry["max_input_tokens"] = min(
                    min(x.max_input_tokens, x.context_tokens - output) for x in models
                )
                entry["capabilities"] = sorted(
                    c for c in models[0].capabilities if all(c in x.capabilities for x in models)
                )
            if profile.max_output_tokens is not None:
                entry["max_output_tokens"] = profile.max_output_tokens
            if profile.vector_space is not None:
                entry["vector_space"] = profile.vector_space
            data.append(entry)
        return {"object": "list", "data": data}


def _to_caller(exc: ProviderError, deployment: Deployment) -> GatewayError:
    if exc.kind == "throttled":
        return GatewayError(
            "rate_limited",
            "The model is busy.",
            retry_after=exc.retry_after or 1,
            reason="provider_throttled",
        )
    if exc.kind == "content_filtered":
        return GatewayError("content_filtered", "The provider's content filter refused this.")
    if exc.kind == "context_overflow":
        return GatewayError(
            "context_overflow",
            "The request is too long for the model.",
            limit_tokens=deployment.model.max_input_tokens,
        )
    return GatewayError(
        "provider_unavailable", "The model did not answer.", reason=f"provider_{exc.kind}"
    )
