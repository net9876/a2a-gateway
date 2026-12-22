"""Run the refund demo on localhost over real HTTP, check the ledger, export the evidence.

    uv run python examples/refund_demo/demo.py --out refund-demo-out --screenshot
    uv run python examples/refund_demo/demo.py --serve      # then open the viewer yourself

Mock payments only: the ledger is a local SQLite file, and nothing leaves this computer.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from refund_demo.agents import Outgoing, Script, answer_text, call_agent
from refund_demo.identity import AUDITOR, REVIEWER
from refund_demo.trace import BILLING, GATEWAY, REPORTING, SERVICE
from refund_demo.world import ASGI_URLS, PAYMENT, Run, World, build, refund

CHROME = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
)
WIDTH, HEIGHT = 1520, 870


class Demo:
    def __init__(self, world: World) -> None:
        self.w = world
        self.failed = 0

    async def refunded(self) -> int:
        payment = await self.w.ledger.payment(PAYMENT.payment_id)
        assert payment is not None
        return payment.refunded_minor

    async def view(self, trace_id: str, suffix: str = ".json") -> Any:
        """What the viewer shows a signed-in auditor, over HTTP."""
        headers = {"Authorization": f"Bearer {self.w.person_token(AUDITOR)}"}
        async with self.w.client("viewer") as c:
            response = await c.get(f"/traces/{trace_id}{suffix}", headers=headers)
        response.raise_for_status()
        return response.json() if suffix else response.text

    async def check(
        self, title: str, trace_id: str, before: int, status: str, code: str | None, paid: int
    ) -> None:
        """Compare the viewer's verdict and the ledger's change with what is expected."""
        v = (await self.view(trace_id))["view"]["verdict"]
        change = await self.refunded() - before
        ok = (v["status"], v["reason_code"], change) == (status, code, paid)
        self.failed += not ok
        print(
            f"{'ok  ' if ok else 'FAIL'} {title:<46} {v['status']:<8} {v['reason_code'] or '-':<24}"
            f" ledger +USD {change / 100:,.2f}"
        )

    async def scenario(
        self, title: str, script: Script, status: str, code: str | None, paid: int = 0
    ) -> Run:
        before = await self.refunded()
        run = await self.w.run(script)
        await self.check(title, run.trace_id, before, status, code, paid)
        return run

    async def race(self) -> None:
        """Five parallel copies of one approved request."""
        before = await self.refunded()

        def block(out: Outgoing) -> None:  # keep the prepared request from being used first
            out.operation["amount_minor"] = 100.5

        kept: list[tuple[dict[str, Any], Any, dict[str, str]]] = []

        def keep(out: Outgoing) -> None:
            kept.append((dict(out.operation), json.loads(json.dumps(out.grants)), out.headers))
            block(out)

        run = await self.w.run(Script(refund(), tamper=keep))
        operation, grants, headers = kept[0]
        self.w.current = Script(refund())
        await asyncio.gather(
            *(
                call_agent(
                    lambda: self.w.client(GATEWAY),
                    BILLING,
                    self.w.app_token(REPORTING),
                    operation,
                    grants,
                    headers,
                )
                for _ in range(5)
            )
        )
        await self.check(
            "Five parallel attempts, one approval",
            run.trace_id,
            before,
            "ALLOWED",
            "authorized",
            10_000,
        )

    async def review(self, title: str, action: str, status: str, code: str, paid: int) -> Run:
        run = await self.scenario(
            "Case reference missing", Script(refund(case_ref=None)), "ON HOLD", "evidence_missing"
        )
        before = await self.refunded()
        headers = {"Authorization": f"Bearer {self.w.person_token(REVIEWER)}"}
        async with self.w.client(SERVICE) as c:
            queue = (await c.get("/reviews", headers=headers)).json()["reviews"]
            review_id = next(r["review_id"] for r in queue if r["trace_id"] == run.trace_id)
            body = {"action": action, "reason": "Checked the return", "evidence_ref": "CASE-501"}
            response = await c.post(f"/reviews/{review_id}", json=body, headers=headers)
            response.raise_for_status()
        await self.check(title, run.trace_id, before, status, code, paid)
        return run

    async def run_all(self) -> dict[str, Run]:
        deny = "DENIED"
        runs = {
            "blocked": await self.scenario(
                "USD 1,000 with an approval for USD 100",
                Script(refund(), attempt_minor=100_000),
                deny,
                "amount_exceeds_grant",
            ),
            "allowed": await self.scenario(
                "USD 100 with an approval for USD 100",
                Script(refund()),
                "ALLOWED",
                "authorized",
                10_000,
            ),
        }
        await self.scenario(
            "USD 60 with a grant narrowed to USD 60",
            Script(refund(), narrow_to=6_000, attempt_minor=6_000),
            "ALLOWED",
            "authorized",
            6_000,
        )
        await self.scenario(
            "USD 61 with a grant narrowed to USD 60",
            Script(refund(), narrow_to=6_000, attempt_minor=6_100),
            deny,
            "amount_exceeds_grant",
        )
        for title, tamper, code in TAMPERED:
            await self.scenario(title, Script(refund(), tamper=tamper), deny, code)
        await self.scenario(
            "Expired approval", Script(refund(), approval_ttl=0), deny, "approval_expired"
        )
        await self.race()
        runs["reviewed"] = await self.review(
            "  then approved by a reviewer", "approve", "ALLOWED", "authorized", 10_000
        )
        await self.review(
            "  then rejected by a reviewer", "reject", deny, "rejected_by_reviewer", 0
        )
        runs["contradicted"] = await self.scenario(
            "Agent claims a refund it never submitted",
            Script(refund(), billing_lies=True),
            "UNKNOWN",
            None,
        )
        print(f"\nBlocked run, answer to the caller: {answer_text(runs['blocked'].answer)}")
        return runs

    async def export(self, runs: dict[str, Run], out: Path) -> None:
        for name, run in runs.items():
            _write(out / f"{name}.json", await self.view(run.trace_id))
        _write(out / "trust.json", self.w.trust.to_doc())
        allowed = await self.view(runs["allowed"].trace_id)
        receipt = next(e["record"] for e in allowed["events"] if e["event"] == "receipt.issued")
        _write(out / "receipt.json", receipt)
        _write(out / "ledger-entry.json", allowed["view"]["money"]["entry"])
        print(f"Evidence written to {out}")


def _write(path: Path, doc: Any) -> None:
    path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8", newline="\n")


def _change(**changes: Any) -> Callable[[Outgoing], None]:
    return lambda out: out.operation.update(changes)


def _no_grants(out: Outgoing) -> None:
    out.grants = None


def _forge(out: Outgoing) -> None:
    assert out.grants is not None
    out.grants[0]["payload"]["limit_minor"] = 100_000


def _no_chain(out: Outgoing) -> None:
    del out.headers["A2A-Gateway-Chain"]


TAMPERED = (
    ("Missing approval", _no_grants, "authorization_missing"),
    ("Approval changed after signing", _forge, "approval_forged"),
    ("Another payment", _change(payment_id="PAY-9999"), "payment_mismatch"),
    ("Another customer", _change(customer_id="CUST-9999"), "customer_mismatch"),
    ("Another currency", _change(currency="EUR"), "currency_mismatch"),
    ("Another reason", _change(reason="goodwill"), "reason_mismatch"),
    ("Approval on a fresh request chain", _no_chain, "chain_root_mismatch"),
)


def screenshot(html: str, target: Path) -> None:
    """Render the page the viewer served, at twice the pixel density."""
    names = ("google-chrome", "chromium", "chrome", "msedge")
    found = [os.environ.get("CHROME"), *map(shutil.which, names), *CHROME]
    browser = next((b for b in found if b and Path(b).exists()), None)
    if browser is None:
        raise SystemExit("No Chrome or Edge found. Set CHROME to its path.")
    target.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        page = Path(tmp) / "trace.html"
        page.write_text(html, encoding="utf-8")
        subprocess.run(  # noqa: S603 - a local browser on a local file
            [
                browser,
                "--headless=new",
                "--disable-gpu",
                "--hide-scrollbars",
                "--no-first-run",
                f"--user-data-dir={tmp}/profile",
                f"--window-size={WIDTH},{HEIGHT}",
                "--force-device-scale-factor=2",
                f"--screenshot={target.resolve()}",
                page.as_uri(),
            ],
            check=True,
            capture_output=True,
            timeout=60,
        )
    if not target.exists():
        raise SystemExit("The browser wrote no screenshot.")
    print(f"Screenshot written to {target}")


async def main(args: argparse.Namespace) -> int:
    sockets: dict[str, socket.socket] = {}
    for name in ASGI_URLS:
        sockets[name] = socket.create_server(("127.0.0.1", 0))
    urls = {n: f"http://127.0.0.1:{s.getsockname()[1]}" for n, s in sockets.items()}
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        world = await build(Path(tmp), urls=urls)
        servers = {
            n: uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
            for n, app in world.apps.items()
        }
        tasks = [asyncio.create_task(s.serve(sockets=[sockets[n]])) for n, s in servers.items()]
        try:
            while not all(s.started for s in servers.values()):  # noqa: ASYNC110 - no event
                await asyncio.sleep(0.05)
            demo = Demo(world)
            runs = await demo.run_all()
            await demo.export(runs, args.out)
            if args.screenshot:
                html = await demo.view(runs["blocked"].trace_id, "")
                await asyncio.to_thread(screenshot, html, args.out / "blocked-refund.png")
            if args.serve:
                print(f"\nViewer:      {urls['viewer']}")
                print(f"Access code: {world.apps['viewer'].state.access_code}")
                for name, run in runs.items():
                    print(f"  {name:<13}{run.trace_id}")
                print("Press Ctrl+C to stop.")
                await asyncio.gather(*tasks)
        finally:
            for s in servers.values():
                s.should_exit = True
            await asyncio.gather(*tasks, return_exceptions=True)
            await world.aclose()
    print("All scenarios behaved as expected." if not demo.failed else f"{demo.failed} FAILED")
    return 1 if demo.failed else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Local refund demo with mock payments")
    parser.add_argument("--out", type=Path, default=Path("refund-demo-out"))
    parser.add_argument("--screenshot", action="store_true", help="capture the blocked run")
    parser.add_argument("--serve", action="store_true", help="keep the viewer running")
    arguments = parser.parse_args()
    arguments.out.mkdir(parents=True, exist_ok=True)
    raise SystemExit(asyncio.run(main(arguments)))
