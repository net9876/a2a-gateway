"""A2A Gateway client: list agents, send a message, read a task. A2A 1.0 over JSON-RPC.

Every failure says whether the agent may have run (``Sent``). Only a call that certainly did
not reach an agent is ever repeated without asking the user; reads are repeated freely.
Addresses come from the configured gateway URL and a checked alias, never from a card, the
agent list or the model.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Literal, cast

import httpx

from chat_orchestrator.catalog import ALIAS, AgentOption, CatalogError, parse_catalog

TokenProvider = Callable[[], Awaitable[str]]
TraceHeaders = Callable[[], dict[str, str]]
Sent = Literal["no", "unknown", "yes"]
"""Did the agent get the message? ``unknown``: the connection broke or timed out."""

# The user's gateway token for the turn that is running, set by the server from the session.
USER_TOKEN: ContextVar[str | None] = ContextVar("chat_user_token", default=None)
MODEL_TOKEN: ContextVar[str | None] = ContextVar("chat_model_token", default=None)


async def user_token() -> str:
    """Token provider for calls on behalf of the user (ADR 0015). No user, no call."""
    token = USER_TOKEN.get()
    if token is None:
        raise RuntimeError("no user token for this turn")
    return token


async def model_token() -> str:
    """The same for the Model Gateway (ADR 0018)."""
    token = MODEL_TOKEN.get()
    if token is None:
        raise RuntimeError("no user token for the model gateway in this turn")
    return token


MAX_ANSWER_CHARS = 8000
MAX_EVIDENCE_ITEMS = 20
MAX_EVIDENCE_CHARS = 8000

# JSON-RPC error codes of A2A 1.0 that the gateway answers with.
_TASK_NOT_FOUND = -32001
_INVALID_AGENT_RESPONSE = -32006
_NOT_RUN = {-32700, -32600, -32601, -32602, -32003, -32004, -32005, -32009}
"""The gateway or the agent's server refused the request before the agent worked on it."""

GRANT_HEADER = "A2A-Gateway-Grant"

# HTTP errors the gateway itself writes before anything is sent to the agent.
_BEFORE_AGENT = {"agent_unavailable", "policy_unavailable", "admission_unavailable"}


class GatewayError(Exception):
    def __init__(
        self, code: str, sent: Sent, retry_after: float | None = None, reason: str | None = None
    ) -> None:
        super().__init__(code)
        self.reason = reason
        """Why the gateway wants the user asked back (``needs_clarification``)."""
        self.code = code
        self.sent: Sent = sent
        self.retry_after = retry_after


@dataclass(frozen=True, slots=True)
class Reply:
    """An agent's answer, reduced to what the dialogue needs."""

    state: str
    """A2A task state without its prefix, e.g. ``COMPLETED``."""
    text: str
    """Text of the artifacts, or of the status message when there are none."""
    evidence: tuple[dict[str, Any], ...] = ()
    """Structured parts exactly as the agent returned them: ``{name, data}``."""
    task_id: str | None = None
    context_id: str | None = None

    @property
    def running(self) -> bool:
        return self.state in ("SUBMITTED", "WORKING", "UNSPECIFIED")


def _list(value: object) -> list[dict[str, Any]]:
    items = cast(list[object], value) if isinstance(value, list) else []
    return [cast(dict[str, Any], i) for i in items if isinstance(i, dict)]


def _texts(parts: object) -> list[str]:
    return [p["text"] for p in _list(parts) if isinstance(p.get("text"), str) and p["text"]]


def _evidence(name: str, parts: object) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for p in _list(parts):
        if "data" in p:
            small = len(json.dumps(p["data"])) <= MAX_EVIDENCE_CHARS
            out.append({"name": name, "data": p["data"] if small else "too large to show"})
        elif "url" in p or "raw" in p:
            # Never a link to click or a file to open: the address came from an agent.
            out.append({"name": name, "data": "file (not shown in this chat)"})
    return out


def _optional(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def parse_task(task: dict[str, Any]) -> Reply:
    raw_status = task.get("status")
    status = cast(dict[str, Any], raw_status) if isinstance(raw_status, dict) else {}
    state = str(status.get("state", "")).removeprefix("TASK_STATE_") or "UNSPECIFIED"
    texts: list[str] = []
    evidence: list[dict[str, Any]] = []
    for artifact in _list(task.get("artifacts")):
        texts += _texts(artifact.get("parts"))
        name = artifact.get("name") or artifact.get("artifactId") or "result"
        evidence += _evidence(str(name), artifact.get("parts"))
    message = status.get("message")
    if isinstance(message, dict) and (not texts or state != "COMPLETED"):
        # A question or a failure is in the status message, whatever artifacts exist.
        said = _texts(cast(dict[str, Any], message).get("parts"))
        texts = said or texts
    return Reply(
        state=state,
        text="\n\n".join(texts)[:MAX_ANSWER_CHARS],
        evidence=tuple(evidence[:MAX_EVIDENCE_ITEMS]),
        task_id=_optional(task.get("id")),
        context_id=_optional(task.get("contextId")),
    )


def parse_reply(result: dict[str, Any]) -> Reply:
    task, message = result.get("task"), result.get("message")
    if isinstance(task, dict):
        return parse_task(cast(dict[str, Any], task))
    if isinstance(message, dict):
        m = cast(dict[str, Any], message)
        return Reply(
            state="COMPLETED",
            text="\n\n".join(_texts(m.get("parts")))[:MAX_ANSWER_CHARS],
            evidence=tuple(_evidence("message", m.get("parts"))[:MAX_EVIDENCE_ITEMS]),
            context_id=_optional(m.get("contextId")),
        )
    raise GatewayError("invalid_answer", "yes")


def _retry_after(resp: httpx.Response) -> float:
    try:
        return min(60.0, max(1.0, float(resp.headers.get("retry-after", "5"))))
    except ValueError:
        return 5.0


def _http_error(resp: httpx.Response) -> GatewayError:
    body: Any = None
    try:
        body = resp.json()
        error = cast(dict[str, Any], body).get("error") if isinstance(body, dict) else None
    except ValueError:
        error = None
    if resp.status_code == 401:
        return GatewayError("gateway_sign_in", "no")
    if resp.status_code == 404:
        return GatewayError("not_available", "no")
    if resp.status_code == 429:
        return GatewayError("rate_limited", "no", _retry_after(resp))
    if error == "clarification_required":  # ADR 0016
        why = cast(dict[str, Any], body).get("reason")
        return GatewayError("needs_clarification", "no", reason=str(why))
    if error in ("approval_required", "task_not_allowed", "grants_unavailable"):
        return GatewayError(str(error), "no")
    if isinstance(error, str) and error.startswith(("grant_", "policy_changed")):
        return GatewayError("task_ended", "no")
    if resp.status_code in (400, 403, 409, 413):
        return GatewayError("refused", "no")
    if error == "user_token_unavailable":  # ADR 0015: refused before the agent was called
        return GatewayError("gateway_sign_in", "no")
    if isinstance(error, str) and error in _BEFORE_AGENT:
        return GatewayError("agent_unavailable", "no")
    # For example a 502/504 of the ingress: the gateway may have passed the message on.
    return GatewayError("unreachable", "unknown")


class GatewayClient:
    def __init__(
        self,
        base_url: str,
        token: TokenProvider,
        http: httpx.AsyncClient,
        *,
        trace_headers: TraceHeaders = dict,
        list_attempts: int = 3,
        list_pause: float = 3.0,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._token = token
        self._http = http
        self._trace = trace_headers
        self._list_attempts = list_attempts
        self._list_pause = list_pause

    async def _headers(self) -> dict[str, str]:
        try:
            token = await self._token()
        except Exception as exc:
            raise GatewayError("gateway_sign_in", "no") from exc
        return {**self._trace(), "Authorization": f"Bearer {token}", "A2A-Version": "1.0"}

    async def list_agents(self) -> dict[str, AgentOption]:
        """One request for all agents. Also what wakes a gateway that scaled to zero, so the
        message after it does not have to wait for that. Reading is safe to repeat."""
        for left in reversed(range(self._list_attempts)):
            try:
                resp = await self._http.get(f"{self._base}/agents", headers=await self._headers())
                if resp.status_code == 200:
                    return parse_catalog(resp.json())
                error = _http_error(resp)
            except httpx.HTTPError:
                error = GatewayError("unreachable", "no")
            except (CatalogError, ValueError):
                raise GatewayError("invalid_answer", "no") from None
            if not left or error.code not in ("unreachable", "rate_limited", "agent_unavailable"):
                raise GatewayError(error.code, "no", error.retry_after)
            await asyncio.sleep(error.retry_after or self._list_pause)
        raise AssertionError("unreachable")

    async def send(
        self,
        alias: str,
        text: str,
        *,
        task_id: str | None = None,
        context_id: str | None = None,
        grant: str | None = None,
    ) -> Reply:
        """SendMessage, once. ``returnImmediately``: the agent answers with the task and works
        on, so no request has to stay open for minutes; :meth:`get_task` reads the result."""
        message: dict[str, Any] = {
            "messageId": uuid.uuid4().hex,
            "role": "ROLE_USER",
            "parts": [{"text": text}],
        }
        if task_id:
            message["taskId"] = task_id
        if context_id:
            message["contextId"] = context_id
        params = {"message": message, "configuration": {"returnImmediately": True}}
        reply = parse_reply(await self._rpc(alias, "SendMessage", params, grant))
        if task_id and reply.task_id not in (None, task_id):
            raise GatewayError("invalid_answer", "yes")
        return reply

    async def start_task(
        self, task_type: str, resource_type: str, resource_id: str, user_text: str
    ) -> str:
        """Has the gateway authorize one task for this user (ADR 0016); returns the root grant.
        ``user_text`` is what the user wrote, never the model's version of it."""
        body = {
            "task": task_type,
            "resource": {"type": resource_type, "id": resource_id},
            "message": user_text,
            "request_id": uuid.uuid4().hex,
        }
        headers = await self._headers()
        try:
            resp = await self._http.post(
                f"{self._base}/v1/task-requests", json=body, headers=headers
            )
            if resp.status_code != 201:
                raise _http_error(resp)
            grant: Any = resp.json().get("grant")
        except httpx.HTTPError:
            raise GatewayError("unreachable", "no") from None
        except (ValueError, AttributeError):
            grant = None
        if not isinstance(grant, str) or not grant:
            raise GatewayError("invalid_answer", "no")
        return grant

    async def get_task(self, alias: str, task_id: str, grant: str | None = None) -> Reply:
        reply = parse_task(await self._rpc(alias, "GetTask", {"id": task_id}, grant))
        if reply.task_id != task_id:
            raise GatewayError("invalid_answer", "yes")
        return reply

    async def _rpc(
        self, alias: str, method: str, params: dict[str, Any], grant: str | None = None
    ) -> dict[str, Any]:
        if not ALIAS.match(alias):
            raise GatewayError("not_available", "no")
        body = {"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": method, "params": params}
        headers = await self._headers()
        if grant:
            headers[GRANT_HEADER] = grant
        try:
            resp = await self._http.post(f"{self._base}/agents/{alias}", json=body, headers=headers)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise GatewayError("unreachable", "no") from None
        except httpx.HTTPError:
            raise GatewayError("unreachable", "unknown") from None
        if resp.status_code != 200:
            raise _http_error(resp)
        try:
            doc: Any = resp.json()
        except ValueError:
            raise GatewayError("invalid_answer", "unknown") from None
        answer = cast(dict[str, Any], doc) if isinstance(doc, dict) else {}
        error = answer.get("error")
        if isinstance(error, dict):
            raise _rpc_error(cast(dict[str, Any], error).get("code"))
        result = answer.get("result")
        if not isinstance(result, dict):
            raise GatewayError("invalid_answer", "unknown")
        return cast(dict[str, Any], result)


def _rpc_error(code: object) -> GatewayError:
    """The error's own text is not shown: it may come from an agent."""
    if code == _TASK_NOT_FOUND:
        return GatewayError("task_not_found", "no")
    if code == _INVALID_AGENT_RESPONSE:
        return GatewayError("answer_withheld", "yes")
    if code in _NOT_RUN:
        return GatewayError("refused", "no")
    return GatewayError("agent_unreachable", "unknown")
