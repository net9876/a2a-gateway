"""Browser sessions, in memory. A conversation belongs to one session and is not visible from any
other, not even one of the same user. They are lost when the app stops (it scales to zero)."""

from __future__ import annotations

import hashlib
import secrets
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, field

from chat_orchestrator.dialogue import Conversation
from chat_orchestrator.sign_in import User

SESSION_SECONDS = 8 * 3600
MAX_SESSIONS = 200
MAX_CHATS = 20


@dataclass(slots=True)
class Session:
    user: User
    expires: float
    chats: OrderedDict[str, Conversation] = field(default_factory=OrderedDict[str, Conversation])

    def new_chat(self) -> Conversation | None:
        """None when every place is taken by a chat that is working."""
        if len(self.chats) >= MAX_CHATS:
            idle = next((c.id for c in self.chats.values() if not c.busy), None)
            if idle is None:
                return None
            del self.chats[idle]
        chat = Conversation()
        self.chats[chat.id] = chat
        return chat


def _key(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Sessions:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._sessions: OrderedDict[str, Session] = OrderedDict()

    def create(self, user: User) -> str:
        now = self._clock()
        for key in [k for k, s in self._sessions.items() if s.expires <= now]:
            del self._sessions[key]
        while len(self._sessions) >= MAX_SESSIONS:
            self._sessions.popitem(last=False)
        token = secrets.token_urlsafe(32)
        # A session that calls the gateway for the user ends with the user's token (ADR 0015).
        seconds = min(SESSION_SECONDS, user.token_seconds or SESSION_SECONDS)
        self._sessions[_key(token)] = Session(user, now + seconds)
        return token

    def get(self, token: str | None) -> Session | None:
        session = self._sessions.get(_key(token)) if token else None
        return session if session and session.expires > self._clock() else None

    def drop(self, token: str | None) -> None:
        if token:
            self._sessions.pop(_key(token), None)


class TurnLimit:
    """Turns per user and hour, over all their sessions: every turn costs model tokens."""

    def __init__(self, per_hour: int, clock: Callable[[], float] = time.monotonic) -> None:
        self._limit = per_hour
        self._clock = clock
        self._turns: dict[str, deque[float]] = {}

    def allow(self, user_id: str) -> bool:
        now = self._clock()
        turns = self._turns.setdefault(user_id, deque())
        while turns and turns[0] <= now - 3600:
            turns.popleft()
        if len(turns) >= self._limit:
            return False
        turns.append(now)
        return True
