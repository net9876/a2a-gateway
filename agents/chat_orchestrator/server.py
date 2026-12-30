"""Web server of the chat: sign-in, the page and a small JSON API.

Environment:
  CHAT_PUBLIC_URL      address in the browser, e.g. https://<app>.<environment domain>
  A2A_GATEWAY_URL      https://<a2a gateway>
  A2A_GATEWAY_SCOPE    api://<a2a gateway app>/.default (calls as the orchestrator itself)
  A2A_GATEWAY_USER_SCOPE   api://<a2a gateway app>/A2A.Access: calls for the signed-in user
                       instead, never as the orchestrator (ADR 0015)
  MODEL_ENDPOINT       https://<account>.openai.azure.com/openai/v1/
  MODEL_DEPLOYMENT     chat model deployment name
  MODEL_GATEWAY_URL    https://<model gateway>, instead of the two above, never both (ADR 0018)
  MODEL_GATEWAY_SCOPE  api://<model gateway app>/Models.Access with A2A_GATEWAY_USER_SCOPE,
                       else .../.default
  MODEL_PROFILE        default "standard"
  AZURE_CLIENT_ID      the orchestrator's managed identity (unset: developer sign-in)
  SIGN_IN_TENANT_ID, SIGN_IN_CLIENT_ID   Entra app the users sign in to
  AGENT_STATE_URL      database for chats (postgresql+asyncpg://... or sqlite+aiosqlite:///...).
                       Unset: chats live in memory only
  AGENT_STATE_ENTRA_AUTH=1   sign in to it with AZURE_CLIENT_ID
  AGENT_STATE_HOURS    how long a chat is kept after its last message (default 24)
  AGENT_STATE_NOTES=1  long-term notes of the user, kept apart from chats
  AGENT_STATE_ANSWERS=1      also save answers of agents, except those of authorized tasks

On localhost only:
  CHAT_LOCAL_USER=1        no sign-in
  A2A_GATEWAY_DEV_TOKEN    gateway token from scripts/dev_token.py
  MODEL_API_KEY            key for a model endpoint without Entra sign-in
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import httpx
from agent_context import export, load_policy
from agent_models import gateway_from
from agent_state import (
    Conflict,
    ConversationStore,
    Full,
    NoteStore,
    Owner,
    Unavailable,
    make_engine,
)
from openai import AsyncOpenAI
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from chat_orchestrator import dialogue, saved, tracing
from chat_orchestrator import notes as note_rules
from chat_orchestrator.dialogue import Conversation, Orchestrator
from chat_orchestrator.gateway import (
    MODEL_TOKEN,
    USER_TOKEN,
    GatewayClient,
    TokenProvider,
    model_token,
    user_token,
)
from chat_orchestrator.planner import Planner
from chat_orchestrator.sessions import MAX_CHATS, Session, Sessions, TurnLimit
from chat_orchestrator.sign_in import EntraSignIn, LocalSignIn, SignIn, SignInError

log = logging.getLogger("chat_orchestrator")

STATIC = Path(__file__).parent / "static"
MODEL_SCOPE = "https://cognitiveservices.azure.com/.default"
EXCHANGE_SCOPE = "api://AzureADTokenExchange/.default"
MAX_BODY = 16 * 1024
MAX_MESSAGE_CHARS = 2000
MAX_MESSAGES = 100
MAX_RUNNING = 4
TURNS_PER_HOUR = 60
SIGN_IN_SECONDS = 600
MAX_SIGN_INS = 200
# One request to the gateway, which itself waits 180 s for an agent. Below the ingress limit (240 s).
GATEWAY_REQUEST_SECONDS = 200.0
_MESSAGE_ID = re.compile(r"^[A-Za-z0-9-]{8,64}$")

SECURITY_HEADERS = {
    "content-security-policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self' data:; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "cache-control": "no-store",
}


def is_local(url: str) -> bool:
    return urlsplit(url).hostname in ("127.0.0.1", "localhost")


class SecurityHeaders:
    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                extra = [(k.encode(), v.encode()) for k, v in SECURITY_HEADERS.items()]
                message["headers"] = [*message.get("headers", []), *extra]
            await send(message)

        await self._app(scope, receive, with_headers if scope["type"] == "http" else send)


@dataclass(slots=True)
class _PendingSignIn:
    flow: dict[str, Any]
    browser: str
    expires: float


def _error(status: int, code: str) -> JSONResponse:
    return JSONResponse({"error": code}, status_code=status)


Handler = Callable[[Request, Session], Awaitable[Response]]


@dataclass(frozen=True, slots=True)
class Keeping:
    store: ConversationStore
    tenant: str
    save_answers: bool = False
    notes: NoteStore | None = None


class Chat:
    def __init__(
        self,
        orchestrator: Orchestrator,
        sign_in: SignIn,
        public_url: str,
        *,
        turns_per_hour: int = TURNS_PER_HOUR,
        keeping: Keeping | None = None,
    ) -> None:
        self._keeping = keeping
        self._policy = load_policy("chat")
        self._note_policy = note_rules.load()
        self._orchestrator = orchestrator
        self._sign_in = sign_in
        self._url = public_url.rstrip("/")
        self._secure = self._url.startswith("https://")
        prefix = "__Host-" if self._secure else ""
        self._session_cookie = f"{prefix}chat"
        self._browser_cookie = f"{prefix}chat-sign-in"
        self._sessions = Sessions()
        self._limit = TurnLimit(turns_per_hour)
        self._pending: dict[str, _PendingSignIn] = {}
        self._running: set[asyncio.Task[None]] = set()

    # ---- sign-in -------------------------------------------------------------------------

    def _set_cookie(self, response: Response, name: str, value: str, seconds: int | None) -> None:
        response.set_cookie(
            name,
            value,
            max_age=seconds,
            path="/",
            secure=self._secure,
            httponly=True,
            samesite="lax",
        )

    async def login(self, request: Request) -> Response:
        now = time.monotonic()
        self._pending = {k: p for k, p in self._pending.items() if p.expires > now}
        if len(self._pending) >= MAX_SIGN_INS:
            return _error(503, "busy")
        try:
            address, state, flow = await self._sign_in.begin(f"{self._url}/auth/callback")
        except Exception as exc:
            log.error("sign-in could not start: %s", type(exc).__name__)
            return RedirectResponse("/?sign_in=failed", status_code=303)
        browser = secrets.token_urlsafe(24)
        self._pending[state] = _PendingSignIn(flow, browser, now + SIGN_IN_SECONDS)
        response = RedirectResponse(address, status_code=303)
        self._set_cookie(response, self._browser_cookie, browser, SIGN_IN_SECONDS)
        return response

    async def callback(self, request: Request) -> Response:
        pending = self._pending.pop(request.query_params.get("state", ""), None)
        browser = request.cookies.get(self._browser_cookie, "")
        failed = RedirectResponse("/?sign_in=failed", status_code=303)
        # The browser that started the sign-in must finish it.
        if (
            pending is None
            or pending.expires <= time.monotonic()
            or not secrets.compare_digest(pending.browser.encode(), browser.encode())
        ):
            return failed
        try:
            user = await self._sign_in.finish(pending.flow, dict(request.query_params))
        except SignInError:
            return failed
        except Exception as exc:
            log.error("sign-in failed: %s", type(exc).__name__)
            return failed
        self._sessions.drop(request.cookies.get(self._session_cookie))
        response = RedirectResponse("/", status_code=303)
        token = self._sessions.create(user)
        await self._load(self._sessions.get(token))
        self._set_cookie(response, self._session_cookie, token, None)
        response.delete_cookie(self._browser_cookie, path="/", secure=self._secure, httponly=True)
        return response

    async def logout(self, request: Request, session: Session) -> Response:
        self._sessions.drop(request.cookies.get(self._session_cookie))
        response = JSONResponse({"ok": True})
        response.delete_cookie(self._session_cookie, path="/", secure=self._secure, httponly=True)
        return response

    # ---- chat ----------------------------------------------------------------------------

    def _signed_in(self, handler: Handler) -> Callable[[Request], Awaitable[Response]]:
        async def endpoint(request: Request) -> Response:
            # A page of another site can send neither this Origin nor JSON without CORS.
            if request.method not in ("GET", "HEAD") and request.headers.get("origin") != self._url:
                return _error(403, "wrong_origin")
            session = self._sessions.get(request.cookies.get(self._session_cookie))
            if session is None:
                return _error(401, "not_signed_in")
            return await handler(request, session)

        return endpoint

    async def me(self, request: Request, session: Session) -> Response:
        has_notes = self._keeping is not None and self._keeping.notes is not None
        return JSONResponse({"name": session.user.name, "notes": has_notes})

    async def chats(self, request: Request, session: Session) -> Response:
        items = [{"id": c.id, "title": c.title} for c in reversed(session.chats.values())]
        return JSONResponse({"chats": items})

    async def new_chat(self, request: Request, session: Session) -> Response:
        chat = session.new_chat()
        return JSONResponse(chat.view(), status_code=201) if chat else _error(429, "too_many_chats")

    async def chat(self, request: Request, session: Session) -> Response:
        chat = session.chats.get(request.path_params["id"])
        return JSONResponse(chat.view()) if chat else _error(404, "not_found")

    async def delete(self, request: Request, session: Session) -> Response:
        chat = session.chats.get(request.path_params["id"])
        if chat is None:
            return _error(404, "not_found")
        if chat.busy:
            return _error(409, "busy")
        if self._keeping is not None:
            try:
                await self._keeping.store.delete(self._owner(session), chat.id)
            except Unavailable:
                return _error(503, "not_deleted")
        session.chats.pop(chat.id, None)
        return JSONResponse({"ok": True})

    async def send(self, request: Request, session: Session) -> Response:
        chat = session.chats.get(request.path_params["id"])
        if chat is None:
            return _error(404, "not_found")
        body = await _json(request)
        text, message_id = body.get("text"), body.get("id")
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_MESSAGE_CHARS:
            return _error(400, "invalid_message")
        if not isinstance(message_id, str) or not _MESSAGE_ID.match(message_id):
            return _error(400, "invalid_message")
        # The browser repeats a request whose answer it did not get: same ID, same message.
        if any(m.id == message_id for m in chat.messages):
            return JSONResponse(chat.view(), status_code=202)
        if len(chat.messages) >= MAX_MESSAGES:
            return _error(409, "chat_full")

        def add() -> None:
            chat.unfinished = None  # the user moved on; its task is not read any more
            chat.messages.append(dialogue.Message("user", text.strip(), id=message_id))

        return self._start(chat, session, add)

    async def retry(self, request: Request, session: Session) -> Response:
        chat = session.chats.get(request.path_params["id"])
        if chat is None:
            return _error(404, "not_found")
        if chat.failure is None and not chat.busy:
            return _error(409, "nothing_to_retry")
        if chat.failure is not None and chat.failure.code == "chat_changed":
            chat.failure = None  # the user has seen it; there is no turn to repeat
            return JSONResponse(chat.view(), status_code=202)
        return self._start(chat, session, lambda: None)

    def _start(self, chat: Conversation, session: Session, prepare: Callable[[], None]) -> Response:
        """Runs the turn in the background; the page polls. No await between the checks and
        ``stage``, so two requests cannot both start one."""
        if chat.busy:
            return _error(409, "busy")
        if len(self._running) >= MAX_RUNNING:
            return _error(503, "server_busy")
        if not self._limit.allow(session.user.id):
            return _error(429, "too_many_turns")
        prepare()
        chat.stage = "finding"
        task = asyncio.create_task(self._run(chat, session))
        self._running.add(task)
        task.add_done_callback(self._running.discard)
        return JSONResponse(chat.view(), status_code=202)

    async def _run(self, chat: Conversation, session: Session) -> None:
        # This task only: turns of other users have their own.
        USER_TOKEN.set(session.user.token)
        MODEL_TOKEN.set(session.user.model_token)
        # Saved before the turn too: if the chat was continued elsewhere, no agent is called.
        if not await self._save(chat, session):
            return
        chat.notes = await self._notes_for_model(session)
        chat.unsaved = self._keeping is not None
        try:
            await self._orchestrator.run(chat)
        finally:
            # Also when the app stops: a cancelled turn still writes what it has.
            last = asyncio.create_task(self._save(chat, session))
            try:
                await asyncio.shield(last)
            except asyncio.CancelledError:
                await last
                raise
            finally:
                chat.unsaved = False

    # ---- saved state ---------------------------------------------------------------------

    def _owner(self, session: Session) -> Owner:
        assert self._keeping is not None
        return Owner(self._keeping.tenant, session.user.id)

    async def _load(self, session: Session | None) -> None:
        if self._keeping is None or session is None:
            return
        try:
            found = await self._keeping.store.load(self._owner(session), MAX_CHATS)
        except Unavailable as exc:
            log.error("chats could not be read: %s", exc)
            return
        for s in found:
            try:
                session.chats[s.id] = saved.restore(s.id, s.version, s.state)
            except (ValueError, KeyError, TypeError):
                log.error("a saved chat could not be read")

    async def _save(self, chat: Conversation, session: Session) -> bool:
        """False when somebody else changed the chat; it then has the saved state. Without the
        database the chat goes on in memory."""
        if self._keeping is None:
            return True
        keeping = self._keeping
        write = secrets.token_hex(16)
        state = saved.dump(chat, self._policy, save_answers=keeping.save_answers)
        store, owner = keeping.store, self._owner(session)
        try:
            chat.version = await store.save(
                owner, chat.id, state, version=chat.version, write=write, unsure=chat.unsure
            )
            chat.unsure = ""
            return True
        except Unavailable as exc:
            chat.unsure = write
            log.error("a chat could not be saved: %s", exc)
            return True
        except Conflict:
            pass
        latest = None
        try:
            if found := await store.get(owner, chat.id):
                latest = saved.restore(found.id, found.version, found.state)
        except (Unavailable, ValueError, KeyError, TypeError):
            log.error("the latest state of a chat could not be read")
        if latest is None:
            session.chats.pop(chat.id, None)  # deleted elsewhere, or not readable
            latest = Conversation(id=chat.id)
        for name in ("messages", "waiting_for_user", "unfinished", "contexts", "asked_about"):
            setattr(chat, name, getattr(latest, name))
        chat.memo, chat.version, chat.unsure = latest.memo, latest.version, ""
        chat.failure = dialogue.Failure("chat_changed", "again", "")
        chat.stage = None
        return False

    # ---- long-term notes -------------------------------------------------------------------

    async def _notes_for_model(self, session: Session) -> tuple[str, ...]:
        """Read again for every turn, so a deleted or expired note is not used any more."""
        if self._keeping is None or self._keeping.notes is None:
            return ()
        try:
            found = await self._keeping.notes.list(self._owner(session))
        except Unavailable as exc:
            log.error("notes could not be read: %s", exc)
            return ()
        return tuple(n.text for n in found if n.sensitivity in self._note_policy.to_model)

    async def notes(self, request: Request, session: Session) -> Response:
        """The user's own form is the only way in: no model and no chat message writes a note."""
        if self._keeping is None or self._keeping.notes is None:
            return _error(404, "not_found")
        store, owner = self._keeping.notes, self._owner(session)
        try:
            if request.method == "DELETE":
                await store.delete(owner, request.path_params["id"])
            elif request.method == "POST":
                body = await _json(request)
                id, text, kind = body.get("id"), body.get("text"), body.get("sensitivity")
                if not isinstance(id, str) or not _MESSAGE_ID.match(id):
                    return _error(400, "invalid_note")
                if not isinstance(text, str) or not isinstance(kind, str):
                    return _error(400, "invalid_note")
                if code := self._note_policy.refusal(text.strip(), kind):
                    return _error(400, code)
                await store.add(owner, id, text.strip(), source="user", sensitivity=kind)
            found = await store.list(owner)
        except Full:
            return _error(409, "too_many_notes")
        except (Conflict, Unavailable) as exc:
            log.error("notes: %s", type(exc).__name__)
            return _error(503, "notes_unavailable")
        return JSONResponse(
            {
                "notes": [
                    {
                        "id": n.id,
                        "text": n.text,
                        "source": n.source,
                        "sensitivity": n.sensitivity,
                        "created": n.created.isoformat(),
                        "expires": n.expires.isoformat(),
                    }
                    for n in found
                ]
            }
        )

    # ---- app -----------------------------------------------------------------------------

    async def healthz(self, request: Request) -> Response:
        return JSONResponse({"status": "ok"})

    async def page(self, request: Request) -> Response:
        html = await asyncio.to_thread((STATIC / "index.html").read_bytes)
        return Response(html, media_type="text/html")

    async def stop(self) -> None:
        for task in list(self._running):
            task.cancel()
        await asyncio.gather(*self._running, return_exceptions=True)

    def app(self, on_stop: Callable[[], Awaitable[None]] | None = None) -> Starlette:
        @asynccontextmanager
        async def lifespan(_: Starlette) -> AsyncIterator[None]:
            yield
            await self.stop()
            if on_stop is not None:
                await on_stop()

        s = self._signed_in
        return Starlette(
            routes=[
                Route("/", self.page),
                Route("/healthz", self.healthz),
                Route("/login", self.login),
                Route("/auth/callback", self.callback),
                Route("/logout", s(self.logout), methods=["POST"]),
                Route("/api/me", s(self.me)),
                Route("/api/chats", s(self.chats), methods=["GET"]),
                Route("/api/chats", s(self.new_chat), methods=["POST"]),
                Route("/api/chats/{id}", s(self.chat), methods=["GET"]),
                Route("/api/chats/{id}", s(self.delete), methods=["DELETE"]),
                Route("/api/chats/{id}/messages", s(self.send), methods=["POST"]),
                Route("/api/chats/{id}/retry", s(self.retry), methods=["POST"]),
                Route("/api/notes", s(self.notes), methods=["GET", "POST"]),
                Route("/api/notes/{id}", s(self.notes), methods=["DELETE"]),
                Mount("/static", StaticFiles(directory=STATIC)),
            ],
            middleware=[Middleware(SecurityHeaders)],
            lifespan=lifespan,
        )


async def _json(request: Request) -> dict[str, Any]:
    """The JSON object in the body, or an empty one when it is anything else or too large."""
    if request.headers.get("content-type", "").partition(";")[0].strip() != "application/json":
        return {}
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            return {}
    try:
        doc: Any = json.loads(bytes(body))
    except ValueError:
        return {}
    return cast(dict[str, Any], doc) if isinstance(doc, dict) else {}


def _azure_tokens(client_id: str | None) -> Callable[[str], str]:
    """Tokens of the managed identity, or of the developer without one. azure-identity caches."""
    from azure.identity import DefaultAzureCredential, ManagedIdentityCredential

    credential = (
        ManagedIdentityCredential(client_id=client_id) if client_id else DefaultAzureCredential()
    )
    return lambda scope: credential.get_token(scope).token


def app_from_env(env: Mapping[str, str]) -> Starlette:
    public_url = env["CHAT_PUBLIC_URL"]
    local = is_local(public_url)
    dev = [n for n in ("CHAT_LOCAL_USER", "A2A_GATEWAY_DEV_TOKEN", "MODEL_API_KEY") if env.get(n)]
    if dev and not local:
        raise ValueError(f"{', '.join(dev)}: only for a chat on localhost")
    if not local and not public_url.startswith("https://"):
        raise ValueError("CHAT_PUBLIC_URL must be https")
    user_scope = env.get("A2A_GATEWAY_USER_SCOPE") or None
    if user_scope and dev:
        raise ValueError(f"A2A_GATEWAY_USER_SCOPE needs real sign-in, not {', '.join(dev)}")
    models = gateway_from(env, for_user=user_scope is not None)
    tokens = _azure_tokens(env.get("AZURE_CLIENT_ID"))

    def provider(scope: str) -> TokenProvider:
        async def get() -> str:
            return await asyncio.to_thread(tokens, scope)

        return get

    async def dev_token() -> str:
        return env["A2A_GATEWAY_DEV_TOKEN"]

    sign_in: SignIn = (
        LocalSignIn()
        if env.get("CHAT_LOCAL_USER")
        else EntraSignIn(
            env["SIGN_IN_TENANT_ID"],
            env["SIGN_IN_CLIENT_ID"],
            lambda: tokens(EXCHANGE_SCOPE),
            user_scope,
            models.scope if models and user_scope else None,
        )
    )
    http = httpx.AsyncClient(
        timeout=httpx.Timeout(GATEWAY_REQUEST_SECONDS, connect=30.0), follow_redirects=False
    )
    gateway = GatewayClient(
        env["A2A_GATEWAY_URL"],
        user_token
        if user_scope
        else dev_token
        if env.get("A2A_GATEWAY_DEV_TOKEN")
        else provider(env["A2A_GATEWAY_SCOPE"]),
        http,
        trace_headers=tracing.headers,
    )
    model = (
        models.client(model_token if user_scope else provider(models.scope))
        if models
        else AsyncOpenAI(
            base_url=env["MODEL_ENDPOINT"],
            api_key=env.get("MODEL_API_KEY") or provider(MODEL_SCOPE),
            timeout=30.0,
            max_retries=1,
        )
    )
    flush = export.configure()
    engine = make_engine(env["AGENT_STATE_URL"], env) if env.get("AGENT_STATE_URL") else None
    keeping = None
    if engine is not None:
        hours = float(env.get("AGENT_STATE_HOURS") or 24)
        if hours <= 0:
            raise ValueError("AGENT_STATE_HOURS must be positive")
        rules = note_rules.load()
        keeping = Keeping(
            ConversationStore(engine, timedelta(hours=hours)),
            env.get("SIGN_IN_TENANT_ID") or "local",
            env.get("AGENT_STATE_ANSWERS") == "1",
            NoteStore(engine, rules.retention, rules.max_notes)
            if env.get("AGENT_STATE_NOTES") == "1"
            else None,
        )

    async def on_stop() -> None:
        await http.aclose()
        await model.close()
        if engine is not None:
            await engine.dispose()
        if flush is not None:
            await asyncio.to_thread(flush)

    planner = (
        Planner(model, models.profile, gateway=True)
        if models
        else Planner(model, env["MODEL_DEPLOYMENT"])
    )
    return Chat(Orchestrator(gateway, planner), sign_in, public_url, keeping=keeping).app(on_stop)


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9200)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    for noisy in ("httpx", "httpx2", "openai", "azure", "msal"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    # No access log: the sign-in callback has the authorization code in its address.
    uvicorn.run(app_from_env(os.environ), host=args.host, port=args.port, access_log=False)


if __name__ == "__main__":
    main()
