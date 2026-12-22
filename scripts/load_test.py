"""Load test: what the gateway adds to a call (NFR-PERF-001: p95 under 20 ms).

    uv run python scripts/load_test.py                       # local, about a minute
    uv run python scripts/load_test.py --database-url postgresql+asyncpg://…

Starts the echo agent and the real gateway as two processes and calls ``SendMessage`` over
HTTP: token check, allow-list, admission, DLP, ownership and audit included. Without
``--database-url`` those stores are in memory; a deployment uses PostgreSQL, where the audit
hash chain runs too. SQLite is for development: it refuses calls when writers collide.

Two numbers per run:

* ``overhead``: the gateway's request span minus its downstream span (OBS-001). This is what
  the requirement asks for.
* ``added``: the median call through the gateway minus the median call straight to the agent,
  as the client sees it. It includes the HTTP server and one more connection.

Calls start at a fixed rate, whether or not earlier ones are answered, so a slow gateway is not
spared. The last phase (``max``) keeps 8 calls in flight instead and shows the throughput limit
of one process; its overhead is mostly waiting for CPU. The load generator, agent, gateway and
database share one machine here. Only loopback addresses are used; there is no option to aim
this at a deployment.
"""

from __future__ import annotations

import os

os.environ.setdefault("OTEL_INSTRUMENTATION_A2A_SDK_ENABLED", "false")

import argparse
import asyncio
import json
import multiprocessing as mp
import platform
import socket
import statistics
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import jwt
import uvicorn
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

ISSUER = "https://load.a2agw.invalid/v2.0"
AUDIENCE = "api://a2agw-load"
CLIENT_ID = "load-client"
TARGET_MS = 20.0
MAX_IN_FLIGHT = 8


def percentile(values: list[float], p: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * p / 100))]


# ---- processes ------------------------------------------------------------------------------


def _serve(app: Any, port: int, stop: Any) -> None:
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
    )

    def wait() -> None:
        stop.wait()
        server.should_exit = True

    threading.Thread(target=wait, daemon=True).start()
    server.run()


def run_agent(port: int, stop: Any) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples"))
    from echo_agent import create_agent_app

    _serve(create_agent_app(f"http://127.0.0.1:{port}/"), port, stop)


def run_gateway(port: int, env: dict[str, str], stop: Any, results: Any) -> None:
    os.environ.update(env)
    from opentelemetry import trace
    from opentelemetry.sdk.trace import ReadableSpan, SpanProcessor, TracerProvider

    downstream: dict[int, float] = {}
    overhead: list[tuple[int, float]] = []

    def took(span: ReadableSpan) -> float:
        return ((span.end_time or 0) - (span.start_time or 0)) / 1e6

    class Overhead(SpanProcessor):
        def on_end(self, span: ReadableSpan) -> None:
            if span.name == "a2agw.downstream" and span.parent is not None:
                downstream[span.parent.span_id] = took(span)
            elif span.name == "a2agw.request" and span.context is not None:
                inner = downstream.pop(span.context.span_id, None)
                if inner is not None:
                    overhead.append((span.end_time or 0, took(span) - inner))

    provider = TracerProvider()
    provider.add_span_processor(Overhead())
    trace.set_tracer_provider(provider)

    from a2agw.app import create_app
    from a2agw.config import Settings

    _serve(create_app(Settings()), port, stop)
    results.put(overhead)


# ---- load -----------------------------------------------------------------------------------


@dataclass
class Phase:
    rate: int
    started_ns: int
    ended_ns: int
    calls: int
    latencies: list[float]


def _body(text: str) -> dict[str, Any]:
    message = {"messageId": uuid.uuid4().hex, "role": "ROLE_USER", "parts": [{"text": text}]}
    return {
        "jsonrpc": "2.0",
        "id": uuid.uuid4().hex,
        "method": "SendMessage",
        "params": {"message": message},
    }


async def drive(url: str, headers: dict[str, str], rate: int, seconds: float) -> Phase:
    """``rate`` calls per second; 0 keeps ``MAX_IN_FLIGHT`` calls open instead."""
    latencies: list[float] = []
    text = "please summarise the open invoices of the last quarter " * 4
    async with httpx.AsyncClient(headers=headers, timeout=30) as http:

        async def call(keep: bool) -> None:
            begin = time.perf_counter()
            resp = await http.post(url, json=_body(text))
            took = (time.perf_counter() - begin) * 1000
            if resp.status_code != 200 or "result" not in resp.json():
                raise RuntimeError(f"call failed: {resp.status_code} {resp.text[:300]}")
            if keep:
                latencies.append(took)

        async def worker(until: float, keep: bool) -> None:
            while time.perf_counter() < until:
                await call(keep)

        async def burst(duration: float, keep: bool) -> None:
            begin = time.perf_counter()
            async with asyncio.TaskGroup() as tasks:
                if rate == 0:
                    for _ in range(MAX_IN_FLIGHT):
                        tasks.create_task(worker(begin + duration, keep))
                    return
                for i in range(int(rate * duration)):
                    await asyncio.sleep(max(0.0, begin + i / rate - time.perf_counter()))
                    tasks.create_task(call(keep))

        await burst(min(2.0, seconds / 4), keep=False)  # connections, caches
        started = time.time_ns()
        await burst(seconds, keep=True)
        return Phase(rate, started, time.time_ns(), len(latencies), latencies)


def _wait_for(url: str) -> dict[str, Any]:
    for _ in range(150):
        try:
            resp = httpx.get(url)
            if resp.status_code < 500:
                return resp.json() if resp.content else {}
        except (httpx.TransportError, ValueError):
            pass
        time.sleep(0.2)
    raise SystemExit(f"nothing answers at {url}")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _registry(root: Path, agent_url: str, pin: str) -> None:
    (root / "agents").mkdir(parents=True)
    (root / "callers").mkdir()
    agent = {
        "alias": "echo",
        "name": "Echo",
        "owner": "load-test",
        "state": "approved",
        "endpoint": agent_url,
        "card_url": agent_url + ".well-known/agent-card.json",
        "card_sha256": pin,
        "allowed_callers": ["load-client"],
        "credential": {"type": "none"},
    }
    caller = {"name": "load-client", "client_id_env": "A2AGW_LOAD_CLIENT_ID"}
    (root / "agents" / "echo.yaml").write_text(yaml.safe_dump(agent), encoding="utf-8")
    (root / "callers" / "load-client.yaml").write_text(yaml.safe_dump(caller), encoding="utf-8")


def _identity(root: Path) -> tuple[Path, str]:
    """A throwaway issuer: its key set as a file, and one token for the caller."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(RSAAlgorithm.to_jwk(key.public_key()))
    jwks = root / "jwks.json"
    jwks.write_text(
        json.dumps({"keys": [jwk | {"kid": "load", "use": "sig", "alg": "RS256"}]}),
        encoding="utf-8",
    )
    now = int(time.time())
    claims = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "azp": CLIENT_ID,
        "sub": CLIENT_ID,
        "iat": now,
        "nbf": now,
        "exp": now + 1800,
    }
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return jwks, jwt.encode(claims, pem, algorithm="RS256", headers={"kid": "load"})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--seconds", type=float, default=8, help="measured time per phase")
    parser.add_argument("--rates", type=int, nargs="+", default=[10, 40], help="calls per second")
    parser.add_argument("--database-url", default=None, help="an empty database for this run")
    parser.add_argument("--fail-over-target", action="store_true", help="exit 1 above 20 ms")
    args = parser.parse_args()

    from a2agw.registry.cards import card_pin

    context = mp.get_context("spawn")
    stop, results = context.Event(), context.Queue()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        agent_port, gateway_port = _free_port(), _free_port()
        agent_url, gateway_url = (
            f"http://127.0.0.1:{agent_port}/",
            f"http://127.0.0.1:{gateway_port}",
        )
        agent = context.Process(target=run_agent, args=(agent_port, stop), daemon=True)
        agent.start()
        card = _wait_for(agent_url + ".well-known/agent-card.json")
        _registry(root / "registry", agent_url, card_pin(card))
        jwks, token = _identity(root)
        env = {
            "A2AGW_LOAD_CLIENT_ID": CLIENT_ID,
            "A2AGW_PUBLIC_URL": gateway_url,
            "A2AGW_ISSUER": ISSUER,
            "A2AGW_AUDIENCES": json.dumps([AUDIENCE]),
            "A2AGW_DEV_JWKS_FILE": str(jwks),
            "A2AGW_REGISTRY_DIR": str(root / "registry"),
            # High enough never to refuse, and still counted.
            "A2AGW_CALLER_RATE": "1000000/min",
            "A2AGW_AGENT_RATE": "1000000/min",
        }
        if args.database_url:
            env["A2AGW_DATABASE_URL"] = args.database_url
            env["A2AGW_DATABASE_MIGRATE_ON_START"] = "true"
        gateway = context.Process(
            target=run_gateway, args=(gateway_port, env, stop, results), daemon=True
        )
        gateway.start()
        _wait_for(gateway_url + "/healthz")
        auth = {"Authorization": f"Bearer {token}", "A2A-Version": "1.0"}
        direct, through = [], []
        for rate in [*args.rates, 0]:
            direct.append(
                asyncio.run(drive(agent_url, {"A2A-Version": "1.0"}, rate, args.seconds / 2))
            )
            through.append(
                asyncio.run(drive(f"{gateway_url}/agents/echo", auth, rate, args.seconds))
            )
        stop.set()
        spans: list[tuple[int, float]] = results.get(timeout=60)
        gateway.join(15)
        agent.join(15)

    database = (args.database_url or "in-memory stores").split(":")[0].split("+")[0]
    print(
        f"{platform.system()}, Python {platform.python_version()}, {os.cpu_count()} CPUs, {database}"
    )
    print(
        "| target rate | calls | calls/s | overhead p50 | overhead p95 | overhead p99 | added p50 |"
    )
    print("| ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    worst = 0.0
    for straight, phase in zip(direct, through, strict=True):
        values = [ms for at, ms in spans if phase.started_ns <= at <= phase.ended_ns]
        rate = phase.calls / ((phase.ended_ns - phase.started_ns) / 1e9)
        added = statistics.median(phase.latencies) - statistics.median(straight.latencies)
        p50, p95, p99 = (percentile(values, p) for p in (50, 95, 99))
        if phase.rate:
            worst = max(worst, p95)
        print(
            f"| {phase.rate or 'max'} | {phase.calls} | {rate:.0f} | {p50:.1f} ms | {p95:.1f} ms "
            f"| {p99:.1f} ms | {added:.1f} ms |"
        )
    if args.fail_over_target and worst > TARGET_MS:
        raise SystemExit(f"overhead p95 {worst:.1f} ms is above {TARGET_MS:.0f} ms")


if __name__ == "__main__":
    main()
