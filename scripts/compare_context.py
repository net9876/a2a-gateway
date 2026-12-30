"""Compare what the models are sent before and after the Context Builder, on the same fixtures.

    uv run python scripts/compare_context.py [--base <commit before ADR 0017>]

Runs the agents' code of both versions against a stand-in model that records each request. No
network and no cost. It shows size, leaks and lost facts of the requests. It cannot show whether a
real model answers better: that needs paid calls.
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import io
import json
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from statistics import median
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BASE = "2cc40566bb0b71f3a6405e27c4f260e649089dc0"
RUNS = 30
USD_PER_INPUT_TOKEN = 0.40 / 1_000_000
"""List price seen for the lab's model on 2026-12-29; only for comparing the two versions."""
RESULT = "AUTHORIZED-RESULT"  # stands for the content of a review under a grant
INTERNAL = "INTERNAL-FIELD"  # a field that no model needs


class Model:
    """Records the requests. Answers with the scripted function calls, then with text."""

    def __init__(self, *script: tuple[str, dict[str, str]]) -> None:
        self.requests: list[list[Any]] = []
        self._script = list(script)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, *, messages: Any, tools: Any, **_: Any) -> Any:
        self.requests.append([list(messages), list(tools)])
        calls = None
        if self._script:
            name, args = self._script.pop(0)
            function = SimpleNamespace(name=name, arguments=json.dumps(args))
            calls = [SimpleNamespace(id="c", type="function", function=function)]
        message = SimpleNamespace(content=None if calls else "Done.", tool_calls=calls)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)


def fixtures(dialogue: Any) -> dict[str, tuple[list[Any], str]]:
    """Name -> conversation, and a text the last request to the model must still have."""

    def said(text: str) -> Any:
        return dialogue.Message("user", text)

    def answer(text: str, **kw: Any) -> Any:
        return dialogue.Message("assistant", text, kind="answer", **kw)

    known = inspect.signature(dialogue.Message).parameters
    grant = {"authorized": "explain-payment-hold on PAY-1042"} if "authorized" in known else {}
    correction = "Correction: never PAY-1030, I only mean PAY-1042."
    long_talk = [said(correction)]
    for i in range(20):
        long_talk += [answer(f"Answer {i}. " + "Details of the policy. " * 60), said(f"And {i}?")]
    ending = "Do NOT include PAY-1030."
    evidence = {"data": {"payment_id": "PAY-1042", "status": "held", "note": INTERNAL}}
    return {
        "first question": ([said("Why is PAY-1042 on hold?")], "PAY-1042"),
        "follow-up after a review": (
            [said("Why is PAY-1042 on hold?"), answer(RESULT, **grant), said("Who can help?")],
            "Who can help?",
        ),
        "evidence with an extra field": (
            [said("Check PAY-1042"), answer("Held.", evidence=(evidence,)), said("And now?")],
            "PAY-1042",
        ),
        "long chat, early correction": (long_talk, correction),
        "long request, limit at its end": (
            [said("Explain PAY-1042. " + "Background text. " * 200 + ending)],
            ending,
        ),
    }


async def run_side() -> dict[str, Any]:
    from chat_orchestrator import dialogue
    from chat_orchestrator.catalog import AgentOption, Skill
    from chat_orchestrator.planner import Planner
    from payment_hold.analyst import Analyst, ToolResult

    skill = Skill("explain", "Explain a hold", "Says why a payment is held.", ("payments",))
    agents = {
        a: AgentOption(a, a, "Explains payment holds of the bank.", (skill,))
        for a in ("payment-hold", "faq")
    }
    out: dict[str, Any] = {}

    async def measure(name: str, needed: str, once: Any) -> None:
        seconds: list[float] = []
        model = Model()
        for _ in range(RUNS):
            started = time.perf_counter()
            model = await once()
            seconds.append(time.perf_counter() - started)
        texts = [json.dumps(r, ensure_ascii=False) for r in model.requests]
        out[name] = {
            "calls": len(texts),
            "tokens": sum((len(t.encode()) + 1) // 2 for t in texts),
            "leaks": sorted({m for m in (RESULT, INTERNAL) for t in texts if m in t}),
            "kept": bool(texts) and needed in texts[-1],
            "ms": round(median(seconds) * 1000, 2),
        }

    for name, (messages, needed) in fixtures(dialogue).items():

        async def ask(messages: list[Any] = messages) -> Model:
            model = Model(("no_agent", {"message": "None."}))
            planner: Any = Planner(model, "m")  # pyright: ignore[reportArgumentType]
            chat = SimpleNamespace(messages=messages)
            history: Any = dialogue._history  # pyright: ignore[reportPrivateUsage]
            more = [planner._policy] if len(inspect.signature(history).parameters) > 1 else []
            await planner.decide(history(chat, *more), agents)
            return model

        await measure(f"chat: {name}", needed, ask)

    records = {
        "get_payment": {"payment_id": "PAY-1042", "status": "held", "reason": "BEN"},
        "get_hold_policy": {"policyId": "MB-1", "version": "1", "markdown": "1. Verify. " * 100},
    }

    @asynccontextmanager
    async def connect(_: dict[str, str]) -> AsyncIterator[Any]:
        async def call(name: str, _: dict[str, str]) -> Any:
            return ToolResult({**records[name], "path": INTERNAL})

        yield call

    async def analyse() -> Model:
        script = (
            ("get_payment", {"payment_id": "PAY-1042"}),
            ("get_hold_policy", {"reason_code": "BEN"}),
        )
        model = Model(*script)
        await Analyst(model, "m", connect).analyse("PAY-1042", "Why?")  # pyright: ignore[reportArgumentType]
        return model

    await measure("agent: payment and policy", "MB-1", analyse)
    return out


def side(agents: Path) -> dict[str, Any]:
    done = subprocess.run(  # noqa: S603 - this script again
        [sys.executable, __file__, "--side", str(agents)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    if done.returncode:
        raise SystemExit(done.stderr)
    return json.loads(done.stdout)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default=BASE)
    parser.add_argument("--side", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.side:
        sys.path.insert(0, args.side)
        print(json.dumps(asyncio.run(run_side())))
        return 0
    archive = subprocess.run(  # noqa: S603 - a commit name from the developer
        ["git", "archive", args.base, "agents"],  # noqa: S607
        cwd=ROOT,
        capture_output=True,
        check=True,
    ).stdout
    with tempfile.TemporaryDirectory() as tmp:
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(tmp, filter="data")
        before = side(Path(tmp) / "agents")
    after = side(ROOT / "agents")

    print("| Fixture | Tokens* before | after | Leaks before | after | Fact kept before | after |")
    print("| --- | --- | --- | --- | --- | --- | --- |")
    for name, b in before.items():
        a = after[name]
        cells = [b["tokens"], a["tokens"], len(b["leaks"]), len(a["leaks"]), b["kept"], a["kept"]]
        print(f"| {name} | " + " | ".join(str(c) for c in cells) + " |")
    for label, rows in (("before", before), ("after", after)):
        total = sum(r["tokens"] for r in rows.values())
        slowest = max(r["ms"] for r in rows.values())
        usd = total * USD_PER_INPUT_TOKEN
        print(f"{label}: {total} tokens*, ${usd:.5f}, slowest fixture {slowest} ms")
    print("* Estimate: two bytes per token, about twice the real number for English text.")
    bad = [n for n, r in after.items() if r["leaks"] or not r["kept"]]
    print("Failed after: " + ", ".join(bad) if bad else "After: no leak, every fact kept.")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
