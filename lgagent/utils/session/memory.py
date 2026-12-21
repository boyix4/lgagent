import asyncio
from collections import deque
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from uuid import uuid4

from ..context import SessionKey
from ..events import AgentEvent, RoundStatus
from .base import BaseSessionService


@dataclass
class _Session:
    author: str | None = None
    children: dict[str, SessionKey] = field(default_factory=dict)
    inbox: deque[AgentEvent] = field(default_factory=deque)
    parent: SessionKey | None = None
    events: list[AgentEvent] = field(default_factory=list)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    round_status: RoundStatus | None = None
    round_id: str | None = None


@dataclass
class _Binding:
    active: bool = True


class InMemorySessionService(BaseSessionService):
    def __init__(self, *, lock_timeout: float = 30) -> None:
        if lock_timeout <= 0:
            raise ValueError("lock_timeout must be positive")
        self._lock_timeout = lock_timeout
        self._sessions: dict[tuple[str | None, str], _Session] = {}
        self._bindings: ContextVar[dict[tuple[str | None, str], _Binding]] = ContextVar(
            "memory_session_bindings", default={},
        )
        self._closed = False

    def _get_session(self, session_id: str, user_id: str | None) -> _Session:
        if self._closed:
            raise RuntimeError("Session service is closed")
        key = self._validate_identity(session_id, user_id)
        binding = self._bindings.get().get(key)
        if binding is not None and not binding.active:
            raise RuntimeError("Session lock binding is no longer active")
        if key not in self._sessions:
            self._sessions[key] = _Session()
        return self._sessions[key]

    async def create_child(self, parent: SessionKey, author: str) -> SessionKey:
        if parent not in self._sessions:
            raise ValueError("Unknown parent session")
        user_id, session_id = parent
        async with self.locked(session_id, user_id=user_id):
            children = self._sessions[parent].children
            if author in children:
                return children[author]
            key = (user_id, uuid4().hex)
            self._sessions[key] = _Session(parent=parent, author=author)
            children[author] = key
            return key

    async def get_children(self, parent: SessionKey) -> dict[str, tuple[str, RoundStatus | None]]:
        session = self._get_session(parent[1], parent[0])
        return {author: (key[1], self._sessions[key].round_status)
                for author, key in session.children.items()}

    async def enqueue(self, child: SessionKey, event: AgentEvent) -> None:
        parent = await self.get_parent(child)
        if parent is None or self._sessions[child].author != event.author or event.role != "assistant":
            raise ValueError("Invalid child report")
        self._sessions[parent].inbox.append(event.model_copy(deep=True))

    async def has_reports(self, key: SessionKey) -> bool:
        return bool(self._get_session(key[1], key[0]).inbox)

    async def receive(self, key: SessionKey) -> AgentEvent | None:
        async with self.locked(key[1], user_id=key[0]):
            session = self._sessions[key]
            if not session.inbox:
                return None
            report = session.inbox[0].model_copy(deep=True)
            session.events.append(session.inbox.popleft())
            return report

    async def get_parent(self, key: SessionKey) -> SessionKey | None:
        if self._closed:
            raise RuntimeError("Session service is closed")
        session = self._sessions.get(self._validate_identity(key[1], key[0]))
        return session.parent if session else None

    @asynccontextmanager
    async def locked(
        self, session_id: str, *, user_id: str | None = None,
    ) -> AsyncIterator[None]:
        session = self._get_session(session_id, user_id)
        key = (user_id, session_id)
        bindings = self._bindings.get()
        if key in bindings:
            yield
            return
        async with asyncio.timeout(self._lock_timeout):
            await session.lock.acquire()
        binding = _Binding()
        token = self._bindings.set({**bindings, key: binding})
        try:
            yield
        finally:
            binding.active = False
            self._bindings.reset(token)
            session.lock.release()

    async def get_events(self, session_id: str, *, user_id: str | None = None) -> list[AgentEvent]:
        session = self._get_session(session_id, user_id)
        return [event.model_copy(deep=True) for event in session.events]

    async def get_round_status(
        self, session_id: str, *, user_id: str | None = None,
    ) -> RoundStatus | None:
        return self._get_session(session_id, user_id).round_status

    async def set_round_status(
        self, session_id: str, round_status: RoundStatus, *,
        user_id: str | None = None, round_id: str | None = None, author: str | None = None,
    ) -> None:
        async with self.locked(session_id, user_id=user_id):
            session = self._get_session(session_id, user_id)
            if author is not None:
                if session.parent and session.author != author:
                    raise ValueError("Child session belongs to another author")
                session.author = author
            session.round_status = round_status
            if round_id is not None:
                session.round_id = round_id

    async def append_events(
        self, session_id: str, events: Iterable[AgentEvent], *, user_id: str | None = None,
    ) -> None:
        async with self.locked(session_id, user_id=user_id):
            session = self._get_session(session_id, user_id)
            session.events.extend([event.model_copy(deep=True) for event in events])

    async def aclose(self) -> None:
        self._closed = True
