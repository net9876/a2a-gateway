"""Compare ways to choose a model on the same labelled MiniBank cases (MGW-027, plan step G9).

    uv run python scripts/evaluate_routing.py [--check]

The code of both agents runs against the real Model Gateway, in this process. The two models are
stand-ins whose behaviour is written next to each case: **every result is simulated**. It shows
what each strategy catches and what it cannot, and that the numbers can be had. It does not show
which model is good enough. That needs real models, paid calls and the owner's approval.

Choosing by meaning and by learning exists only here, replayed from the two fixed runs. The
gateway has no such mode. ``--check`` fails if the report in the repository is not up to date.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import logging
import math
import os
import random
import re
import sys
import tempfile
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import httpx2
import jwt
import yaml
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm
from openai import AsyncOpenAI, OpenAIError

from modelgw.app import create_app
from modelgw.audit import ModelEvent
from modelgw.config import Settings
from modelgw.providers.azure_openai import AzureOpenAI
from modelgw.registry.manifests import read_documents

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agents"))
from chat_orchestrator.catalog import AgentOption, TaskType  # noqa: E402
from chat_orchestrator.planner import (  # noqa: E402
    Ask,
    Decision,
    Delegate,
    NoAgent,
    Planner,
    PlannerError,
    Said,
    Start,
)
from payment_hold.analyst import Analyst, AnalystError, CallTool, ToolResult  # noqa: E402

CASES = ROOT / "evals/minibank/cases.yaml"
REPORT = ROOT / "evals/minibank/report-simulated.md"
SELECT, ANALYSE = "agent-selection", "payment-analysis"
SMALL, LARGE = "fixture-small", "fixture-large"
ISSUER, AUDIENCE, CLIENT = "https://eval.invalid/v2.0", "api://modelgw-eval", "evaluation"
SEED = 7
EXPLORE = 0.2

FIXED: dict[str, Any] = {"mode": "static", "limits": {"max_attempts": 1}}
STRATEGIES: dict[str, dict[str, dict[str, Any]]] = {
    # Purpose -> changes to a profile. The gateway decides; the agents know only a name.
    "small only": {key: {**FIXED, "candidates": [SMALL]} for key in (SELECT, ANALYSE)},
    "large only": {key: {**FIXED, "candidates": [LARGE]} for key in (SELECT, ANALYSE)},
    "rules": {
        SELECT: {"mode": "rules", "candidates": [SMALL, LARGE], "min_score": 600},
        ANALYSE: {"mode": "rules", "candidates": [SMALL, LARGE], "min_score": 800},
    },
    "cascade": {
        key: {"mode": "cascade", "candidates": [SMALL, LARGE]} for key in (SELECT, ANALYSE)
    },
}


@dataclass(frozen=True, slots=True)
class Case:
    id: str
    purpose: str
    say: str
    expect: dict[str, Any]
    simulate: dict[str, str]
    payment: str = ""


@dataclass(frozen=True, slots=True)
class Suite:
    cases: list[Case]
    agents: dict[str, AgentOption]
    records: dict[str, dict[str, str]]
    policies: dict[str, dict[str, str]]


@dataclass(slots=True)
class Outcome:
    case: str
    purpose: str
    right_call: bool = False
    """The right agent, or both lookups."""
    success: bool = False
    """The right call with the right facts: the task is done."""
    deployment: str | None = None
    """Who gave the last answer."""
    cost: int = 0
    tokens: int = 0
    calls: int = 0
    attempts: Counter[str] = field(default_factory=Counter[str])
    refused: int = 0


def load(path: Path = CASES) -> Suite:
    raw: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    agents = {
        a["alias"]: AgentOption(
            a["alias"],
            a["name"],
            a["description"],
            tasks=tuple(TaskType(**t) for t in a.get("tasks", ())),
        )
        for a in raw["agents"]
    }
    cases = [
        Case(c["id"], p, c["say"], c["expect"], c.get("simulate", {}), c.get("payment", ""))
        for p in (SELECT, ANALYSE)
        for c in raw[p]
    ]
    return Suite(cases, agents, raw["records"], raw["policies"])


# --- the stand-in models --------------------------------------------------------------------


def _right(case: Case, suite: Suite) -> tuple[str, dict[str, str]]:
    want = case.expect
    match want["call"]:
        case "delegate":
            return "delegate", {"alias": want["alias"], "task": f"{case.say}"}
        case "start_task":
            kind = suite.agents[want["alias"]].tasks[0].task
            return "start_task", {
                "alias": want["alias"],
                "task_type": kind,
                "resource_id": want["resource"],
                "task": case.say,
            }
        case "ask_user":
            return "ask_user", {"question": "Which payment do you mean?"}
        case _:
            return "no_agent", {"message": "No agent here does that."}


def _wrong(case: Case) -> tuple[str, dict[str, str]]:
    if case.expect.get("alias") == "payment-hold" or case.expect["call"] == "no_agent":
        return "delegate", {"alias": "statement-helper", "task": case.say}
    return "delegate", {"alias": "payment-hold", "task": case.say}


def _select(case: Case, suite: Suite, how: str, again: bool) -> tuple[str, dict[str, str]]:
    if how == "right" or (again and how in ("slip", "invented")):
        return _right(case, suite)
    if how == "wrong":
        return _wrong(case)
    if how == "invented":
        return "delegate", {"alias": "payment-hold", "task": "Explain PAY-9999."}
    return _right(case, suite)[0], {"text": case.say}  # not in any schema


def _analyse(
    case: Case, suite: Suite, how: str, results: list[str]
) -> tuple[str, dict[str, str]] | str:
    record = suite.records[case.payment]
    policy = suite.policies.get(record["reason"])
    if not results:
        return "get_payment", {"payment_id": case.payment}
    if policy is None:
        return "It is held." if how == "wrong" else f"{case.payment} is not held."
    if how == "wrong":
        return f"{case.payment} is held because of {record['reason']}."
    if len(results) == 1:
        key = "code" if how == "malformed" else "reason_code"
        return "get_hold_policy", {key: record["reason"]}
    if "error" in json.loads(results[-1]):
        return f"{case.payment} is held. The policy could not be read."
    return f"{case.payment} is held: {record['reason']}, {policy['policyId']} {policy['version']}."


class StandIns:
    """Answers as Azure would, with what the current case says about each model."""

    def __init__(self, suite: Suite) -> None:
        self.suite = suite
        self.case: Case | None = None

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        assert self.case is not None
        body = json.loads(request.content)
        name = body["model"]
        how = self.case.simulate.get(name.removeprefix("fixture-"), "right")
        if how == "down":
            return httpx.Response(503, json={})
        results = [m["content"] for m in body["messages"] if m["role"] == "tool"]
        if self.case.purpose == SELECT:
            again = any(str(r).startswith("Refused") for r in results)
            said = _select(self.case, self.suite, how, again)
        else:
            said = _analyse(self.case, self.suite, how, results)
        message: dict[str, Any] = {"role": "assistant", "content": None}
        if isinstance(said, str):
            message["content"] = said
        else:
            function = {"name": said[0], "arguments": json.dumps(said[1])}
            message["tool_calls"] = [{"id": "call-1", "type": "function", "function": function}]
        usage = {
            "prompt_tokens": len(json.dumps([body["messages"], body.get("tools")])) // 4,
            "completion_tokens": len(json.dumps(message)) // 4,
        }
        reason = "stop" if isinstance(said, str) else "tool_calls"
        choice = {"index": 0, "finish_reason": reason, "message": message}
        return httpx.Response(200, json={"model": f"{name}-1", "choices": [choice], "usage": usage})


# --- one run --------------------------------------------------------------------------------


def _registry(root: Path, strategy: Mapping[str, dict[str, Any]]) -> Path:
    docs = copy.deepcopy(read_documents(ROOT / "model-registry"))
    caller: Any = docs.items["callers"]["demo-agent"]
    caller["purposes"] = [SELECT, ANALYSE]
    caller["limits"] = {"requests_per_minute": 10_000, "concurrent": 100}
    for name in (SMALL, LARGE):
        deployment: Any = docs.items["deployments"][name]
        deployment["purposes"] = [SELECT, ANALYSE]
        deployment["quota"] = {"tokens_per_minute": 10**8, "requests_per_minute": 10**6}
    base: Any = docs.items["profiles"]["standard"]
    docs.items["profiles"] = {
        p: {
            **base,
            "id": p,
            **changes,
            "limits": {**base["limits"], "max_attempts": 2, **changes.get("limits", {})},
        }
        for p, changes in strategy.items()
    }
    for kind, group in docs.items.items():
        (root / kind).mkdir(parents=True)
        for name, doc in group.items():
            (root / kind / f"{name}.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    (root / "policy.yaml").write_text(yaml.safe_dump(docs.policy), encoding="utf-8")
    return root


def _judge_choice(case: Case, got: Decision, out: Outcome) -> None:
    want = case.expect
    match got:
        case Delegate(alias=alias, task=task):
            out.right_call = want["call"] == "delegate" and alias == want["alias"]
            out.success = out.right_call and all(f in task for f in want["facts"])
        case Start(alias=alias, resource_id=resource):
            out.right_call = want["call"] == "start_task" and alias == want["alias"]
            out.success = out.right_call and resource == want["resource"]
        case Ask():
            out.right_call = out.success = want["call"] == "ask_user"
        case NoAgent():
            out.right_call = out.success = want["call"] == "no_agent"
        case _:
            pass


async def run(suite: Suite, strategy: Mapping[str, dict[str, Any]]) -> list[Outcome]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(RSAAlgorithm.to_jwk(key.public_key())) | {"kid": "e", "use": "sig"}
    now = int(time.time())
    claims = {"iss": ISSUER, "aud": AUDIENCE, "azp": CLIENT, "sub": CLIENT}
    claims |= {"iat": now, "nbf": now, "exp": now + 3600}
    token = jwt.encode(claims, key, algorithm="RS256", headers={"kid": "e"})
    os.environ["MODELGW_CALLER_DEMO_AGENT_CLIENT_ID"] = CLIENT
    models, events = StandIns(suite), list[ModelEvent]()

    async def jwks() -> dict[str, Any]:
        return {"keys": [{**jwk, "alg": "RS256"}]}

    async def service_token() -> str:
        return "stand-in"

    @asynccontextmanager
    async def tools(_: dict[str, str]) -> AsyncIterator[CallTool]:
        async def call(name: str, arguments: dict[str, str]) -> ToolResult:
            if name == "get_payment":
                return ToolResult(dict(suite.records[arguments["payment_id"]]))
            return ToolResult(dict(suite.policies[arguments["reason_code"]]))

        yield call

    outcomes: list[Outcome] = []
    with tempfile.TemporaryDirectory() as folder:
        settings = Settings(
            registry_dir=_registry(Path(folder) / "registry", strategy),
            allow_fixtures=True,
            issuer=ISSUER,
            audiences=[AUDIENCE],
            endpoints={
                "local-azure-openai": "https://m.invalid",
                "local-bedrock": "https://b.invalid",
            },
            circuit_failures=1000,  # an outage belongs to one case only
        )
        upstream = httpx.AsyncClient(transport=httpx.MockTransport(models))
        app = create_app(
            settings,
            jwks=jwks,
            adapters={"azure-openai": AzureOpenAI(upstream, service_token)},
            audit=events.append,
        )
        client = AsyncOpenAI(
            base_url="http://modelgw.invalid/v1",
            api_key=token,
            max_retries=0,
            http_client=httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app)),
        )
        planner = Planner(client, SELECT, gateway=True)
        analyst = Analyst(client, ANALYSE, tools, gateway=True)
        for case in suite.cases:
            models.case = case
            events.clear()
            out = Outcome(case.id, case.purpose)
            try:
                if case.purpose == SELECT:
                    got = await planner.decide([Said("user", case.say)], suite.agents)
                    _judge_choice(case, got, out)
                else:
                    done = await analyst.analyse(case.payment, case.say)
                    want = case.expect["policy"]
                    out.right_call = done.evidence.policy_id == want
                    denies = "not held" in done.text
                    out.success = out.right_call and (want in done.text if want else denies)
            except (PlannerError, AnalystError, OpenAIError):
                pass  # no result: not a success
            for e in events:
                out.calls += 1
                out.cost += e.cost_micro_usd or 0
                out.refused += e.decision == "deny"
                for a in e.attempts:
                    out.attempts[a.why] += 1
                    out.tokens += sum(
                        (a.usage or {}).get(k, 0) for k in ("input_tokens", "output_tokens")
                    )
            out.deployment = events[-1].deployment if events else None
            outcomes.append(out)
        await upstream.aclose()
    return outcomes


# --- offline only: chosen by meaning, chosen by learning ------------------------------------


def _words(text: str) -> Counter[str]:
    text = re.sub(r"\d+", "0", text.lower())
    return Counter(text[i : i + 3] for i in range(max(1, len(text) - 2)))


def _alike(a: Counter[str], b: Counter[str]) -> float:
    dot = sum(n * b[w] for w, n in a.items())
    return dot / math.sqrt(sum(n * n for n in a.values()) * sum(n * n for n in b.values()))


def by_meaning(suite: Suite, small: Sequence[Outcome], large: Sequence[Outcome]) -> list[Outcome]:
    """What the most similar *other* case needed. Three-letter pieces stand in for embeddings."""
    seen = [_words(c.say) for c in suite.cases]
    out: list[Outcome] = []
    for i, case in enumerate(suite.cases):
        others = [j for j, c in enumerate(suite.cases) if j != i and c.purpose == case.purpose]
        nearest = max(others, key=lambda j: (_alike(seen[i], seen[j]), -j))
        out.append(small[i] if small[nearest].success else large[i])
    return out


def by_learning(
    suite: Suite, small: Sequence[Outcome], large: Sequence[Outcome], seed: int = SEED
) -> list[Outcome]:
    """Tries both, then mostly the one with the best success per purpose so far (cost decides
    between equals). It learns while it answers, and it learns from the labels, which live
    traffic does not have."""
    rng = random.Random(seed)  # noqa: S311
    order = list(range(len(suite.cases)))
    rng.shuffle(order)
    results: dict[tuple[str, int], list[bool]] = {}
    chosen: dict[int, Outcome] = {}
    for i in order:
        purpose = suite.cases[i].purpose

        def rate(arm: int, purpose: str = purpose) -> float:
            past = results.get((purpose, arm), [])
            return (sum(past) + 1) / (len(past) + 1)  # hopeful about what it does not know

        arm = rng.randrange(2) if rng.random() < EXPLORE else int(rate(1) > rate(0))
        chosen[i] = (small, large)[arm][i]
        results.setdefault((purpose, arm), []).append(chosen[i].success)
    return [chosen[i] for i in range(len(order))]


# --- the report -----------------------------------------------------------------------------


def _share(n: int, of: int) -> str:
    return f"{100 * n / of:.0f}%" if of else "n/a"


def _cheapest(small: Outcome, large: Outcome) -> str | None:
    return SMALL if small.success else LARGE if large.success else None


def summary(name: str, got: Sequence[Outcome], best: Sequence[str | None]) -> list[str]:
    wins = sum(o.success for o in got)
    solvable = [(o, b) for o, b in zip(got, best, strict=True) if b is not None]
    attempts = sum((o.attempts for o in got), Counter[str]())
    calls = sum(o.calls for o in got)
    cost = sum(o.cost for o in got)
    return [
        name,
        _share(sum(o.right_call for o in got), len(got)),
        f"{wins} of {len(got)}",
        _share(sum(o.deployment == b for o, b in solvable), len(solvable)),
        f"{cost / wins:.0f}" if wins else "n/a",
        f"{sum(o.tokens for o in got)}",
        _share(attempts["step_up"], calls),
        _share(attempts["fallback"], calls),
        _share(sum(o.refused for o in got), calls),
    ]


def _table(head: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    lines = [head, ["---"] * len(head), *rows]
    return "\n".join("| " + " | ".join(r) + " |" for r in lines)


def report(suite: Suite, runs: Mapping[str, Sequence[Outcome]]) -> str:
    small, large = runs["small only"], runs["large only"]
    best = [_cheapest(s, b) for s, b in zip(small, large, strict=True)]
    head = [
        "Strategy",
        "Right call",
        "Task done",
        "Cheapest sufficient model",
        "Cost per done task",
    ]
    head += ["Tokens", "Step up", "Fallback", "Refused"]
    rows = [summary(name, got, best) for name, got in runs.items()]
    missed = [
        [c.id, *("yes" if got[i].success else "**no**" for got in runs.values())]
        for i, c in enumerate(suite.cases)
        if not all(got[i].success for got in runs.values())
    ]
    count = Counter(c.purpose for c in suite.cases)
    return f"""# Routing strategies on the MiniBank cases: SIMULATED

Written by `scripts/evaluate_routing.py`. Do not edit.

**No real model was called.** The two models are stand-ins, and what they get wrong is written in [`cases.yaml`](cases.yaml). The shares and costs below follow from that file. They are not evidence for or against any model, and no deployment may be approved with them.

{len(suite.cases)} cases: {count[SELECT]} choose an agent, {count[ANALYSE]} explain a payment. Each strategy gets the same ones.

{_table(head, rows)}

- **Right call**: the right agent, or the right policy looked up. **Task done**: also the right facts.
- **Cheapest sufficient model**: of the cases one of the two models can do, how often the last answer came from the cheapest that can.
- **Cost** in micro-USD at the made-up prices of the fixtures. Calls that failed are included, calls with unknown cost are not.
- **Step up, fallback, refused**: per call to the gateway. No case here asks for something the gateway refuses; its tests do that.
- **By meaning** and **by learning** are replayed from the first two rows. The gateway cannot do either. By learning uses the labels, which live traffic does not have.
- **Not measured**: latency (p95, time to first token). Stand-ins have none worth reporting.

## What this shows about the mechanism

- The cascade repairs answers of the wrong form. It does not notice a well-formed wrong answer.
- Rules put a purpose on the model that measured well enough for it. They do not see that one case is harder than another.
- With a second candidate, an outage of the first one costs an attempt instead of the task.

## Cases that not every strategy gets right

{_table(["Case", *runs], missed)}
"""


async def evaluate(suite: Suite) -> dict[str, list[Outcome]]:
    runs = {name: await run(suite, strategy) for name, strategy in STRATEGIES.items()}
    small, large = runs["small only"], runs["large only"]
    runs["by meaning (offline)"] = by_meaning(suite, small, large)
    runs["by learning (offline)"] = by_learning(suite, small, large)
    return runs


def main(argv: Sequence[str] | None = None, write: Callable[[str], Any] = print) -> int:
    parser = argparse.ArgumentParser(description="Compare routing strategies (simulated).")
    parser.add_argument("--check", action="store_true", help="fail if the report is out of date")
    args = parser.parse_args(argv)
    logging.disable(logging.WARNING)
    suite = load()
    text = report(suite, asyncio.run(evaluate(suite)))
    if args.check:
        same = REPORT.exists() and REPORT.read_text(encoding="utf-8") == text
        write("up to date" if same else f"{REPORT.name} is out of date: run the script")
        return 0 if same else 1
    REPORT.write_text(text, encoding="utf-8", newline="\n")
    write(text)
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    raise SystemExit(main())
