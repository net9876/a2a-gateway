"""One place around every model call: build the request, measure it, record the usage (CTX-007).

Spans and metrics hold sizes, counts and names from the policy file, never content or IDs. Every
call also reserves and settles its tokens at the budget connection (CTX-006).
"""

from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any

from opentelemetry import metrics, trace
from opentelemetry.metrics import Meter
from opentelemetry.trace import SpanKind, Status, StatusCode

from agent_context.budget import Budget, BudgetExceeded, Unmetered
from agent_context.builder import Built, ContextOverflow, Item, Message, Report, build
from agent_context.policy import ContextPolicy

TOKENS = (64, 128, 256, 512, 1024, 2048, 4096, 8192, 16384, 32768)
SECONDS = (0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.1, 0.5, 1, 2.5, 5, 10, 30, 60)
SHARES = (0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1)


class Instruments:
    def __init__(self, meter: Meter) -> None:
        def histogram(name: str, unit: str, description: str, buckets: Sequence[float]) -> Any:
            return meter.create_histogram(
                name, unit, description, explicit_bucket_boundaries_advisory=buckets
            )

        self.section = histogram(
            "agent.context.section.size", "{token}", "Estimated tokens of a section.", TOKENS
        )
        self.utilization = histogram(
            "agent.context.utilization", "1", "Estimated input as a share of the limit.", SHARES
        )
        self.build = histogram(
            "agent.context.build.duration", "s", "Time to build a request.", SECONDS
        )
        self.items = meter.create_counter(
            "agent.context.items", "{item}", "Items shortened or left out."
        )
        self.overflows = meter.create_counter(
            "agent.context.overflows", "{request}", "Requests refused: a mandatory item too large."
        )
        self.summaries = meter.create_counter(
            "agent.context.summaries", "{summary}", "Summaries by result."
        )
        self.budget = meter.create_counter(
            "agent.model.budget.refusals", "{request}", "Calls the budget refused."
        )
        self.usage = histogram(
            "agent.model.token.usage", "{token}", "Tokens the provider reported.", TOKENS
        )
        self.duration = histogram(
            "agent.model.call.duration", "s", "Duration of a model call.", SECONDS
        )


instruments = Instruments(metrics.get_meter("agent_context"))
tracer = trace.get_tracer("agent_context")


class ModelCall:
    def __init__(self, built: Built) -> None:
        self.messages: list[Message] = built.messages
        self.report: Report = built.report
        self.usage: dict[str, int] = {}

    def answered(self, response: Any) -> None:
        """Takes the token counts from a provider's response, when it has them."""
        usage = getattr(response, "usage", None)
        for kind, name in (("input", "prompt_tokens"), ("output", "completion_tokens")):
            value = getattr(usage, name, None)
            if isinstance(value, int):
                self.usage[kind] = value


@asynccontextmanager
async def model_call(
    policy: ContextPolicy,
    items: Sequence[Item],
    tools: Sequence[Any] = (),
    *,
    budget: Budget | None = None,
    task: str = "",
) -> AsyncIterator[ModelCall]:
    """Raises ``ContextOverflow`` or ``BudgetExceeded`` before the block runs, so nothing is sent.
    ``task`` names the business task at the budget; it is not in any metric."""
    budget = budget or Unmetered()
    label = {"policy": policy.name}
    with tracer.start_as_current_span(
        "context.model_call",
        kind=SpanKind.CLIENT,
        attributes={"context.policy": f"{policy.name}@{policy.version}"},
        record_exception=False,  # an exception's text may quote content
        set_status_on_exception=False,
    ) as span:
        started = time.perf_counter()
        try:
            call = ModelCall(build(policy, items, tools))
        except ContextOverflow as exc:
            instruments.overflows.add(1, {**label, "section": exc.section})
            span.set_attribute("context.overflow", exc.section)
            span.set_status(Status(StatusCode.ERROR, "context_overflow"))
            raise
        built = time.perf_counter()
        report = call.report
        instruments.build.record(built - started, label)
        instruments.utilization.record(report.total / report.limit, label)
        for section, tokens in report.tokens.items():
            instruments.section.record(tokens, {**label, "section": section})
            span.set_attribute(f"context.tokens.{section}", tokens)
        for result, count in (("shortened", report.shortened), ("omitted", report.omitted)):
            if count:
                instruments.items.add(count, {**label, "result": result})
            span.set_attribute(f"context.{result}", count)
        span.set_attribute("context.limit", report.limit)
        call_id = uuid.uuid4().hex
        try:
            if policy.budget_required and not (budget.enforces and task):
                raise BudgetExceeded("no budget is connected")
            await budget.reserve(task, call_id, report.total + policy.output_tokens)
        except BudgetExceeded:
            instruments.budget.add(1, label)
            span.set_status(Status(StatusCode.ERROR, "budget_exceeded"))
            raise
        started = time.perf_counter()
        outcome = "ok"
        try:
            yield call
        except BaseException as exc:  # a cancelled call is not an answered one
            outcome = "error"
            span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
            raise
        finally:
            seconds = time.perf_counter() - started
            instruments.duration.record(seconds, {**label, "outcome": outcome})
            for kind, tokens in call.usage.items():
                instruments.usage.record(tokens, {**label, "type": kind})
                span.set_attribute(f"model.tokens.{kind}", tokens)
            known = {"input", "output"} <= call.usage.keys()
            await budget.settle(task, call_id, sum(call.usage.values()) if known else None)
