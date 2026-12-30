"""One request: who asks, what may answer, one call, one audit line (ADR 0018, ADR 0020)."""

from __future__ import annotations

import base64
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping
from contextlib import aclosing
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime
from typing import Any, NoReturn, cast

import anyio
import anyio.to_thread

from a2agw.identity.principal import Principal
from a2agw.identity.tokens import AuthError, EntraTokenVerifier
from modelgw import grants, telemetry
from modelgw.audit import Attempt, ModelEvent, Sink
from modelgw.budget import BudgetRefused, Ledger, Reservation
from modelgw.contract import ChatRequest, Options, parse_chat, parse_embeddings, parse_json
from modelgw.errors import GatewayError
from modelgw.grants import Grant, GrantCheck
from modelgw.limits import TEMPORARY, Limits
from modelgw.providers.base import Adapter, Answer, Piece, ProviderError, Usage, Vectors
from modelgw.registry.manifests import Caller, Deployment, Kind, ModelRegistry, Profile
from modelgw.routing import Need, higher, room, select, usable_profile
from modelgw.state import Decision, State, dispatch_key, owner_of
from modelgw.tokens import PER_MESSAGE, Count, in_bytes
from modelgw.verify import problem

log = logging.getLogger(__name__)

ReadBody = Callable[[], Awaitable[bytes]]
Emit = Callable[[dict[str, Any]], Awaitable[None]]

LEDGER_SECONDS = 5.0
_KEY = re.compile(r"[\x21-\x7e]{8,200}")
_TRACE = re.compile(r"[0-9a-f]{2}-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}")


@dataclass(frozen=True, slots=True)
class _Asked:
    registry: ModelRegistry
    caller: Caller
    key: str
    owner: str
    body: dict[str, Any]
    grant: str | None
    """The value the caller sent. Asked about again for every attempt, never logged."""
    scopes: tuple[str, ...]
    principal: Principal


class _Retryable(GatewayError):
    """No usable answer arrived. Another deployment may be asked."""


@dataclass(slots=True)
class _Job:
    """One request, across its attempts."""

    asked: _Asked
    profile: Profile
    need: Need
    body: dict[str, Any]
    seconds: float
    reasons: list[str] = field(default_factory=list[str])
    sent: bool = False
    """Something went to the caller, so nothing may be repeated."""
    check: str | None = None


type Call[T] = Callable[[Adapter, Deployment, str, Attempt], Awaitable[T]]


@dataclass(frozen=True, slots=True)
class _Render:
    """Our answers in the shape of the contract."""

    options: Options
    job: _Job
    event: ModelEvent

    def envelope(self, kind: str) -> dict[str, Any]:
        gateway: dict[str, Any] = {
            "version": 1,
            "decision_id": self.event.decision_id,
            "reasons": [self.job.profile.mode, *self.job.reasons],
            "attempts": len(self.event.attempts),
            "profile_version": self.event.profile_version,
            "policy_version": self.event.policy_version,
            "price_version": self.event.price_version,
        }
        if self.job.check:
            gateway["check"] = self.job.check
        if self.options.correlation_id:
            gateway["correlation_id"] = self.options.correlation_id
        return {
            "id": self.event.decision_id,
            "object": kind,
            "created": int(time.time()),
            "model": self.job.profile.id,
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
        limits: Limits | None = None,
        grant_check: GrantCheck | None = None,
        ledger: Ledger | None = None,
        counters: Mapping[str, Count] | None = None,
        today: Callable[[], date] = _today,
    ) -> None:
        self.state = state
        self.verifier = verifier
        self._adapters = adapters
        self._endpoints = endpoints
        self._audit = audit
        self._limits = limits or Limits()
        self._grants = grant_check
        self._ledger = ledger
        self._counters = counters or {}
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
            if not sent:
                event.first_piece_ms = round((time.monotonic() - started) * 1000, 1)
            sent = True
            await emit(piece)

        try:
            principal = await self.authenticate(headers)
            event.of(principal)
            registry = self._registry()
            caller = self._caller(registry, principal)
            with self._limits.slot(caller):
                asked = await self._admit(headers, read, principal, registry, caller, event)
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
            try:
                telemetry.record(event, headers, time.time_ns())
            except Exception:  # never costs an answer or an audit line
                log.exception("a request could not be measured")
            self._audit(event)

    async def _admit(
        self,
        headers: Mapping[str, str],
        read: ReadBody,
        principal: Principal,
        registry: ModelRegistry,
        caller: Caller,
        event: ModelEvent,
    ) -> _Asked:
        """What does not depend on the kind of request."""
        sent = [headers[h] for h in grants.HEADERS if h in headers]
        if len(sent) > 1:
            raise GatewayError(
                "invalid_request", "Send one grant, not two.", field="A2A-Gateway-Grant"
            )
        scopes = [f"caller:{caller.id}"]
        if principal.user_id is not None:
            scopes.append(f"user:{principal.tenant_id}/{principal.user_id}")
        if sent:
            found = await self._grant(sent[0], caller, principal)
            event.grant, event.root_id, event.task = found.id, found.root_id, found.task
            scopes.append(f"task:{found.root_id}")
        key = headers.get("idempotency-key", "")
        if not _KEY.fullmatch(key):
            raise GatewayError(
                "invalid_request",
                "Idempotency-Key is required: 8 to 200 visible characters.",
                field="Idempotency-Key",
            )
        return _Asked(
            registry,
            caller,
            dispatch_key(principal.key, key),
            owner_of(principal.key),
            parse_json(await read()),
            sent[0] if sent else None,
            tuple(scopes),
            principal,
        )

    async def _grant(self, value: str, caller: Caller, principal: Principal) -> Grant:
        """Valid now, and given to this caller for this user: a grant is no bearer token."""
        if self._grants is None:  # never ignored: a revoked grant would look like a valid one
            raise grants.unavailable("grant_check_not_connected")
        found = await self._grants.status(value)
        if caller.holder is None or found.holder != caller.holder:
            raise grants.refused("grant_not_held")
        if (found.user_id, found.tenant_id) != (principal.user_id, principal.tenant_id):
            raise grants.refused("grant_other_user")
        return found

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
        # What the provider reads is a little shorter than this text, so the count is not too low.
        text = json.dumps(request.forward, ensure_ascii=False)
        marks = PER_MESSAGE * len(request.forward["messages"])
        counted = await self._count(asked.registry, profile, [text], marks)
        need = replace(need, input_tokens=counted[0], output_tokens=limit)
        job = _Job(asked, profile, need, request.forward, self._seconds(profile, request.options))
        before = await self._stepping_up(job, request.escalate_from, event)
        render = _Render(request.options, job, event)

        async def stream(a: Adapter, d: Deployment, address: str, attempt: Attempt) -> None:
            pieces = a.stream(d, address, request.forward, limit)
            await self._stream(d, pieces, render, emit, attempt)

        async def whole(a: Adapter, d: Deployment, address: str, attempt: Attempt) -> Answer:
            answer = await a.chat(d, address, request.forward, limit)
            self._settle(d, answer.usage, attempt)
            await self._check_model(d, answer.model, attempt, event)
            return answer

        async def ready() -> None:
            await self._once(asked, before)

        if request.stream:
            await self._attempts(job, stream, ready, event)
            event.decision, event.reason = "allow", profile.mode
            return None
        checked = profile.mode == "cascade"
        answer = await self._attempts(
            job,
            whole,
            ready,
            event,
            (lambda a: problem(request.forward, a.choice)) if checked else None,
        )
        event.decision, event.reason = "allow", profile.mode
        event.finish_reason = str(answer.choice["finish_reason"])
        if checked and before is None:
            await self._offer_step_up(job, event)
        return render.answer(answer)

    async def _stream(
        self,
        deployment: Deployment,
        pieces: AsyncIterator[Piece],
        render: _Render,
        emit: Emit,
        attempt: Attempt,
    ) -> None:
        """Nothing goes out before the model has named itself, and nothing is ever repeated."""
        named = False
        usage: Usage | None = None
        event = render.event
        async with aclosing(cast(AsyncGenerator[Piece], pieces)):
            async for piece in pieces:
                if piece.usage is not None:
                    usage = piece.usage
                    self._settle(deployment, usage, attempt)
                if piece.model is not None:
                    await self._check_model(deployment, piece.model, attempt, event)
                    named = True
                if piece.delta is None and piece.finish_reason is None:
                    continue
                if not named:
                    await self._check_model(deployment, "", attempt, event)
                event.finish_reason = piece.finish_reason or event.finish_reason
                render.job.sent = True
                await emit(render.piece(piece))
        event.show(attempt)
        await emit(render.last(usage))

    async def _embed(self, asked: _Asked, emit: Emit, event: ModelEvent) -> dict[str, Any]:
        request = parse_embeddings(asked.body)
        event.inputs = len(request.inputs)
        profile = self._profile(asked, request.options, "embedding", event)
        need = self._need(asked, request.options, frozenset(), event)
        total, longest = await self._count(asked.registry, profile, request.inputs)
        need = replace(need, input_tokens=total, longest=longest)
        job = _Job(asked, profile, need, {}, self._seconds(profile, request.options))

        async def call(a: Adapter, d: Deployment, address: str, attempt: Attempt) -> Vectors:
            made = await a.embed(d, address, request.inputs, request.encoding)
            usage = Usage(made.input_tokens, 0) if made.input_tokens is not None else None
            self._settle(d, usage, attempt)
            await self._check_model(d, made.model, attempt, event)
            if len(made.data) != len(request.inputs) or any(
                _dimensions(v) != d.model.dimensions for v in made.data
            ):  # vectors of another size would spoil an index unnoticed (MGW-015)
                await self._block(d, "vectors of another size", attempt)
            return made

        async def ready() -> None:
            await self._once(asked, None)

        made = await self._attempts(job, call, ready, event)
        event.decision, event.reason = "allow", profile.mode
        out = _Render(request.options, job, event).envelope("list")
        out["data"] = [
            {"object": "embedding", "index": i, "embedding": v} for i, v in enumerate(made.data)
        ]
        out["gateway"]["vector_space"] = profile.vector_space
        tokens = made.input_tokens or 0
        out["usage"] = {"prompt_tokens": tokens, "total_tokens": tokens}
        return out

    async def _count(
        self, registry: ModelRegistry, profile: Profile, texts: list[str], extra: int = 0
    ) -> tuple[dict[str, int], dict[str, int]]:
        """All texts together and the longest one, for each tokenizer of the profile (MGW-026)."""
        names = {registry.deployments[c].model.tokenizer for c in profile.candidates}

        def work() -> tuple[dict[str, int], dict[str, int]]:
            sizes = {n: [self._counters.get(n, in_bytes)(x) for x in texts] for n in names}
            return (
                {n: sum(v) + extra for n, v in sizes.items()},
                {n: max(v) for n, v in sizes.items()},
            )

        return await anyio.to_thread.run_sync(work)  # a long text would hold up everybody

    # --- attempts (MGW-020 to MGW-022) -----------------------------------------------------

    async def _attempts[T](
        self,
        job: _Job,
        call: Call[T],
        ready: Callable[[], Awaitable[None]],
        event: ModelEvent,
        check: Callable[[T], str | None] | None = None,
    ) -> T:
        """Ask one deployment after another until an answer is good enough or a limit is reached.

        A *step up* follows an answer of the wrong form, at most once, to a higher tier. A
        *fallback* follows no answer, to the same tier or a higher one; to a lower one only if
        the profile allows it. Each attempt passes all filters again.
        """
        ends = time.monotonic() + job.seconds
        why = "first"
        kept: tuple[T, Attempt, str] | None = None  # an answer of the wrong form
        error: GatewayError | None = None
        profile = job.profile
        for left in reversed(range(profile.max_attempts)):
            if why == "first":
                registry = job.asked.registry
                deployment = self._choose(registry, profile, job.need, event, job.body)
            else:
                if job.asked.grant is not None:  # the end of the task ends the request as well
                    await self._grant(job.asked.grant, job.asked.caller, job.asked.principal)
                found = self._next(job, event, why)
                if found is None:
                    break
                deployment, why = found
            attempt = Attempt(
                why,
                deployment.id,
                deployment.model.id,
                deployment.price.id,
                deployment.price.version,
            )
            reservation = Reservation(
                f"{event.decision_id}:{len(event.attempts) + 1}",
                job.asked.scopes,
                job.need.most(deployment),
            )
            held = False
            try:
                held = await self._reserve(reservation, profile, attempt)
                if why == "first":
                    await ready()
            except BaseException as exc:
                if held:
                    await self._account(reservation, attempt, nothing_sent=True)
                if why == "first" or not isinstance(exc, GatewayError):
                    raise
                error = error or exc
                event.detail = (event.detail or {}) | {f"no_{why}": [exc.reason]}
                break
            if why != "first":
                job.reasons.append("escalated_schema" if why == "step_up" else why)
            attempt.after_ms = round((time.monotonic() - event.began) * 1000, 1)
            event.attempts.append(attempt)
            event.show(attempt)
            try:
                value = await self._attempt(job, call, deployment, attempt, ends, left > 0)
            except GatewayError as exc:
                error = exc
                if not isinstance(exc, _Retryable) or job.sent or ends <= time.monotonic():
                    if kept is not None:
                        break
                    raise
                why = "fallback"
                job.need = replace(job.need, min_tier=deployment.model.tier)
            else:
                attempt.check = check(value) if check else None
                if attempt.check is None:
                    job.check = None
                    return value
                kept = (value, attempt, attempt.check)
                if "escalated_schema" in job.reasons or "escalated_by_caller" in job.reasons:
                    break
                why = "step_up"
                job.need = replace(job.need, min_tier=deployment.model.tier + 1)
            finally:
                if held:
                    await self._account(reservation, attempt)
                event.show(attempt)
            if attempt.billed == "no":
                spent = 0
            else:  # an unknown cost counts in full
                known = attempt.cost_micro_usd
                spent = reservation.micro_usd if known is None else known
            job.need = replace(
                job.need,
                tried=job.need.tried | {deployment.id},
                spent=job.need.spent + spent,
            )
        if kept is not None:  # better than nothing, and the answer says what is wrong with it
            value, attempt, job.check = kept
            event.show(attempt)
            return value
        assert error is not None
        raise error

    async def _reserve(self, r: Reservation, profile: Profile, attempt: Attempt) -> bool:
        """Whether something is reserved. A required budget that cannot be asked stops the call
        (MGW-005); with ``measure`` the ledger only takes notes."""
        if self._ledger is None:
            if profile.budget_required:
                raise GatewayError(
                    "gateway_unavailable",
                    "This profile needs a budget, and no ledger is connected.",
                    reason="ledger_not_connected",
                )
            return False
        attempt.reserved_micro_usd = r.micro_usd
        try:
            with anyio.fail_after(LEDGER_SECONDS):
                await self._ledger.reserve(r)
            return True
        except BudgetRefused as exc:
            if not profile.budget_required:
                attempt.ledger = "over_budget"
                return False
            raise GatewayError(
                "budget_exceeded",
                "The budget is used up.",
                scope=exc.scope,
                reason=f"budget_{exc.scope}",
            ) from None
        except Exception:
            log.exception("the ledger cannot be asked")
            if not profile.budget_required:
                attempt.ledger = "failed"
                return False
            # It may have been reserved although no answer came.
            await self._account(r, attempt, nothing_sent=True)
            raise GatewayError(
                "gateway_unavailable", "Try again later.", reason="ledger_unavailable"
            ) from None

    async def _account(
        self, r: Reservation, attempt: Attempt, *, nothing_sent: bool = False
    ) -> None:
        """Once per reservation, also when the caller has gone. If it fails, the reservation
        stays: money counts as spent rather than as free."""
        assert self._ledger is not None
        with anyio.CancelScope(shield=True):
            try:
                with anyio.fail_after(LEDGER_SECONDS):
                    if nothing_sent or attempt.billed == "no":
                        await self._ledger.release(r.id)
                        attempt.ledger = "released"
                    else:
                        cost = attempt.cost_micro_usd if attempt.billed == "yes" else None
                        await self._ledger.settle(r.id, cost)
                        attempt.ledger = "settled" if cost is not None else "unknown"
            except Exception:
                log.exception("reservation %s was not closed", r.id)
                attempt.ledger = "failed"

    def _next(self, job: _Job, event: ModelEvent, why: str) -> tuple[Deployment, str] | None:
        """The registry of this moment decides, not the one the request began with."""
        registry = self.state.registry
        caller = job.asked.caller
        if registry is None or ("caller", caller.id) in registry.suspended:
            return None
        caller = registry.callers.get(caller.id)
        profile = usable_profile(registry, caller, job.profile.id) if caller else None
        if profile is None:
            return None
        needs = [(job.need, why)]
        if why == "fallback" and profile.allow_downgrade:
            needs.append((replace(job.need, min_tier=0), "downgrade"))
        for need, kind in needs:
            try:
                return self._choose(registry, profile, need, None, job.body), kind
            except GatewayError as exc:
                event.detail = (event.detail or {}) | {f"no_{kind}": exc.extra.get("reasons")}
        return None

    async def _attempt[T](
        self,
        job: _Job,
        call: Call[T],
        deployment: Deployment,
        attempt: Attempt,
        ends: float,
        more: bool,
    ) -> T:
        """One provider call: its deadline and what its failure means."""
        started = time.monotonic()
        seconds = ends - started
        if more and job.profile.attempt_seconds is not None:
            seconds = min(seconds, job.profile.attempt_seconds)
        adapter = self._adapters[deployment.model.provider]
        address = self._endpoints[deployment.endpoint]
        use = self._limits.begin(deployment, job.need.tokens(deployment) + job.need.output_tokens)
        try:
            with anyio.fail_after(seconds):
                value = await call(adapter, deployment, address, attempt)
        except TimeoutError:
            attempt.provider_error = "deadline"
            self._limits.failed(deployment)
            raise _Retryable("deadline_exceeded", "The model did not answer in time.") from None
        except ProviderError as exc:
            attempt.provider_error = exc.kind
            if attempt.usage is None:
                attempt.billed = exc.billed
            if exc.kind in ("throttled", "unavailable"):
                self._limits.failed(deployment, exc.retry_after)
            raise _to_caller(exc, deployment) from None
        finally:
            attempt.duration_ms = round((time.monotonic() - started) * 1000, 1)
            if attempt.usage is not None:
                use.tokens = attempt.usage["input_tokens"] + attempt.usage["output_tokens"]
        self._limits.worked(deployment)
        return value

    async def _stepping_up(
        self, job: _Job, decision_id: str | None, event: ModelEvent
    ) -> Decision | None:
        """The caller found its own rule broken and asks for a stronger model."""
        if decision_id is None:
            return None
        event.escalated_from = decision_id
        found = await self._asking(self.state.recall(decision_id, job.asked.owner))
        if found is None or found.profile != job.profile.id or job.profile.mode != "cascade":
            raise GatewayError(
                "invalid_request",
                "This decision cannot be stepped up from.",
                field="gateway/escalate_from",
                reason="unknown_decision",
            )
        job.need = replace(job.need, min_tier=found.tier + 1)
        job.reasons.append("escalated_by_caller")
        return found

    async def _offer_step_up(self, job: _Job, event: ModelEvent) -> None:
        if "escalated_schema" in job.reasons:
            return  # one step up per request, whoever asks for it
        tier = job.asked.registry.deployments[str(event.deployment)].model.tier
        offer = Decision(event.decision_id, job.asked.owner, job.profile.id, tier)
        try:
            await self.state.remember(offer)
        except Exception:  # the answer is there and paid; only the step up is lost
            log.exception("decision %s cannot be stepped up from", event.decision_id)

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

    def _seconds(self, profile: Profile, options: Options) -> float:
        asked = options.deadline_ms
        return min(profile.deadline_seconds, asked / 1000 if asked else profile.deadline_seconds)

    def _choose(
        self,
        registry: ModelRegistry,
        profile: Profile,
        need: Need,
        event: ModelEvent | None,
        body: dict[str, Any],
    ) -> Deployment:
        """The best eligible deployment. ``event`` gets the reasons against the others."""
        if ("profile", profile.id) in registry.suspended:
            raise GatewayError(
                "no_eligible_deployment",
                "This profile is suspended.",
                reasons=["profile_suspended"],
                reason="profile_suspended",
            )
        waits: dict[str, int] = {}

        def connection(d: Deployment) -> str | None:
            if (problem := self._connection(d, body)) is not None:
                return problem
            busy = self._limits.refusal(d, need.tokens(d) + need.output_tokens)
            if busy is not None:
                waits[d.id] = busy[1]
            return busy[0] if busy else None

        eligible, refused = select(registry, profile, need, self._today(), connection)
        if event is not None:
            event.refused = refused or None
        if eligible:
            return eligible[0]
        reasons = sorted({r for why in refused.values() for r in why})
        soon = [name for name, why in refused.items() if set(why) <= TEMPORARY]
        if soon:  # it would be allowed, only not at this moment
            quota = any("quota" in refused[name] for name in soon)
            raise GatewayError(
                "rate_limited" if quota else "provider_unavailable",
                "The models for this request are busy or not answering.",
                reasons=reasons,
                reason="quota" if quota else "circuit_open",
                retry_after=min(waits[name] for name in soon),
            )
        short = [registry.deployments[n] for n, why in refused.items() if why == ("context",)]
        if short:
            raise GatewayError(
                "context_overflow",
                "The request is too long for the model.",
                limit_tokens=max(room(d, need.output_tokens) for d in short),
            )
        raise GatewayError(
            "no_eligible_deployment",
            "No approved model may answer this request.",
            reasons=reasons,
        )

    async def _asking[T](self, question: Awaitable[T]) -> T:
        try:
            return await question
        except Exception:
            log.exception("the state cannot be asked")
            raise GatewayError(
                "gateway_unavailable", "Try again later.", reason="state_unavailable"
            ) from None

    async def _once(self, asked: _Asked, before: Decision | None) -> None:
        """The last checks before something is sent."""
        if not await self._asking(self.state.first_use(asked.key)):
            raise GatewayError(
                "already_dispatched",
                "This Idempotency-Key was used. Its answer was not kept.",
            )
        if before is not None and not await self._asking(self.state.use(before)):
            raise GatewayError(
                "invalid_request",
                "This decision cannot be stepped up from.",
                field="gateway/escalate_from",
                reason="unknown_decision",
            )

    def _settle(self, deployment: Deployment, u: Usage | None, attempt: Attempt) -> None:
        if u is None:
            return
        attempt.usage = asdict(u)
        attempt.cost_micro_usd = deployment.price.cost(
            u.input_tokens, u.output_tokens, u.cached_input_tokens, u.cache_write_tokens
        )
        attempt.billed = "yes"

    async def _check_model(
        self, deployment: Deployment, answered: str, attempt: Attempt, event: ModelEvent
    ) -> None:
        expected = self._adapters[deployment.model.provider].expects(deployment)
        if answered != expected:
            event.detail = {"expected": expected, "answered": answered[:128]}
            await self._block(deployment, f"answered as {answered[:128] or 'nobody'}", attempt)

    async def _block(self, deployment: Deployment, why: str, attempt: Attempt) -> NoReturn:
        attempt.provider_error = "model_mismatch"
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
                "available": bool(usable)
                and (self._ledger is not None or not profile.budget_required),
            }
            if usable:
                models = [d.model for d in usable.values()]
                output = profile.max_output_tokens or 0
                entry["max_input_tokens"] = min(room(d, output) for d in usable.values())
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
        return _Retryable(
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
    kind = _Retryable if exc.kind == "unavailable" else GatewayError
    return kind("provider_unavailable", "The model did not answer.", reason=f"provider_{exc.kind}")
