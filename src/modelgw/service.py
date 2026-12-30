"""One request: who asks, what may answer, one call, one audit line (ADR 0018, ADR 0020)."""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict
from datetime import UTC, date, datetime
from typing import Any

import anyio

from a2agw.identity.principal import Principal
from a2agw.identity.tokens import AuthError, EntraTokenVerifier
from modelgw.audit import ModelEvent, Sink
from modelgw.contract import ChatRequest, parse_chat, parse_json
from modelgw.errors import GatewayError
from modelgw.providers.base import Adapter, Answer, ProviderError
from modelgw.registry.manifests import Caller, Deployment, ModelRegistry, Profile
from modelgw.routing import Need, higher, select, usable_profile
from modelgw.state import State, dispatch_key

log = logging.getLogger(__name__)

ReadBody = Callable[[], Awaitable[bytes]]

GRANT_HEADERS = ("a2a-gateway-grant", "a2a-gateway-delegation")
_KEY = re.compile(r"[\x21-\x7e]{8,200}")
_TRACE = re.compile(r"[0-9a-f]{2}-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}")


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

    # --- one generation --------------------------------------------------------------------

    async def chat(self, headers: Mapping[str, str], read: ReadBody) -> dict[str, Any]:
        """The answer, or ``GatewayError``. Either way there is exactly one audit event. The body
        is read after the caller is known."""
        started = time.monotonic()
        event = ModelEvent("model.call", "deny", f"mgw-{uuid.uuid4().hex}")
        if trace := _TRACE.fullmatch(headers.get("traceparent", "")):
            event.trace_id = trace[1]
        try:
            return await self._chat(headers, read, event)
        except GatewayError as exc:
            event.reason = exc.reason
            if exc.status >= 500:
                event.decision = "error"
            exc.extra.setdefault("decision_id", event.decision_id)
            raise
        except BaseException as exc:
            event.decision = "error"
            event.reason = (
                "cancelled" if isinstance(exc, anyio.get_cancelled_exc_class()) else "internal"
            )
            raise
        finally:
            event.duration_ms = round((time.monotonic() - started) * 1000, 1)
            self._audit(event)

    async def _chat(
        self, headers: Mapping[str, str], read: ReadBody, event: ModelEvent
    ) -> dict[str, Any]:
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
        request = parse_chat(parse_json(await read()))
        event.correlation_id = request.correlation_id
        profile, need, limit = self._ask(registry, caller, request, event)
        deployment = self._choose(registry, profile, need, event)
        if profile.budget_required:
            raise GatewayError(
                "gateway_unavailable",
                "This profile needs a budget, and no ledger is connected.",
                reason="ledger_not_connected",
            )
        try:
            fresh = await self.state.first_use(dispatch_key(principal.key, key))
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
        seconds = float(profile.deadline_seconds)
        if request.deadline_ms is not None:
            seconds = min(seconds, request.deadline_ms / 1000)
        answer = await self._call(deployment, request, limit, seconds, event)
        await self._check_model(deployment, answer, event)
        event.decision = "allow"
        event.reason = profile.mode
        event.finish_reason = str(answer.choice["finish_reason"])
        return self._render(request, profile, answer, event)

    def _ask(
        self, registry: ModelRegistry, caller: Caller, request: ChatRequest, event: ModelEvent
    ) -> tuple[Profile, Need, int]:
        event.policy_version = registry.policy_version
        profile = usable_profile(registry, caller, request.profile)
        if profile is None or profile.kind != "generation":
            raise GatewayError("unknown_profile", "There is no such profile for this caller.")
        event.profile, event.profile_version = profile.id, profile.version
        purpose = request.purpose
        if purpose is None and len(caller.purposes) == 1:
            (purpose,) = caller.purposes
        if purpose not in caller.purposes:
            raise GatewayError(
                "invalid_request",
                "Name a purpose this caller is registered for.",
                field="gateway/purpose",
                reason="purpose_not_registered",
            )
        event.purpose = purpose
        data_class = higher(caller.data_class, request.data_class)
        event.data_class = data_class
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
        return profile, Need(data_class, purpose, request.needs), limit

    def _reachable(self, d: Deployment) -> bool:
        return d.endpoint in self._endpoints and d.model.provider in self._adapters

    def _choose(
        self, registry: ModelRegistry, profile: Profile, need: Need, event: ModelEvent
    ) -> Deployment:
        if ("profile", profile.id) in registry.suspended:
            raise GatewayError(
                "no_eligible_deployment",
                "This profile is suspended.",
                reasons=["profile_suspended"],
                reason="profile_suspended",
            )
        eligible, refused = select(registry, profile, need, self._today(), self._reachable)
        event.refused = refused or None
        if not eligible:
            raise GatewayError(
                "no_eligible_deployment",
                "No approved model may answer this request.",
                reasons=sorted({r for why in refused.values() for r in why}),
            )
        return eligible[0]

    async def _call(
        self,
        deployment: Deployment,
        request: ChatRequest,
        limit: int,
        seconds: float,
        event: ModelEvent,
    ) -> Answer:
        event.deployment, event.model = deployment.id, deployment.model.id
        event.price, event.price_version = deployment.price.id, deployment.price.version
        # Until the provider says otherwise, also if we are cut off.
        event.billed = "unknown"
        adapter = self._adapters[deployment.model.provider]
        address = self._endpoints[deployment.endpoint]
        try:
            with anyio.fail_after(seconds):
                answer = await adapter.chat(deployment, address, request.forward, limit)
        except TimeoutError:
            event.provider_error = "deadline"
            raise GatewayError("deadline_exceeded", "The model did not answer in time.") from None
        except ProviderError as exc:
            event.billed, event.provider_error = exc.billed, exc.kind
            raise _to_caller(exc, deployment) from None
        if answer.usage is not None:
            u = answer.usage
            event.usage = asdict(u)
            event.cost_micro_usd = deployment.price.cost(
                u.input_tokens, u.output_tokens, u.cached_input_tokens, u.cache_write_tokens
            )
            event.billed = "yes"
        return answer

    async def _check_model(self, deployment: Deployment, answer: Answer, event: ModelEvent) -> None:
        expected = self._adapters[deployment.model.provider].expects(deployment)
        if answer.model == expected:
            return
        event.provider_error = "model_mismatch"
        event.detail = {"expected": expected, "answered": answer.model[:128]}
        try:
            await self.state.block(deployment.id, f"answered as {answer.model[:128]}")
        except Exception:  # blocked on this replica; the refusal below stands either way
            log.exception("deployment %s could not be suspended for all replicas", deployment.id)
        raise GatewayError(
            "provider_unavailable",
            "Another model answered than the registered one.",
            reason="model_mismatch",
        )

    def _render(
        self, request: ChatRequest, profile: Profile, answer: Answer, event: ModelEvent
    ) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": event.decision_id,
            "object": "chat.completion",
            "created": int(time.time()),
            "model": profile.id,
            "choices": [answer.choice],
            "gateway": {
                "version": 1,
                "decision_id": event.decision_id,
                "reasons": [profile.mode],
                "attempts": 1,
                "profile_version": profile.version,
                "policy_version": event.policy_version,
                "price_version": event.price_version,
            },
        }
        if request.correlation_id:
            out["gateway"]["correlation_id"] = request.correlation_id
        if (u := answer.usage) is not None:
            out["usage"] = {
                "prompt_tokens": u.input_tokens,
                "completion_tokens": u.output_tokens,
                "total_tokens": u.input_tokens + u.output_tokens,
                "prompt_tokens_details": {"cached_tokens": u.cached_input_tokens},
                "completion_tokens_details": {"reasoning_tokens": u.reasoning_tokens},
            }
        return out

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
                    found, _ = select(registry, profile, need, self._today(), self._reachable)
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
