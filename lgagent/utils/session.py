from collections.abc import Iterable
from dataclasses import dataclass, field
from threading import Lock, RLock

from .events import AgentEvent


@dataclass
class _Session:
    events: list[AgentEvent] = field(default_factory=list)
    lock: RLock = field(default_factory=RLock)


class InMemorySessionService:
    def __init__(self) -> None:
        self._sessions: dict[tuple[str | None, str], _Session] = {}
        self._lock = Lock()

    def _get_session(self, session_id: str, user_id: str | None) -> _Session:
        if not session_id.strip():
            raise ValueError("session_id must be non-empty")
        if user_id is not None and not user_id.strip():
            raise ValueError("user_id must be non-empty")
        key = (user_id, session_id)
        with self._lock:
            if key not in self._sessions:
                self._sessions[key] = _Session()
            return self._sessions[key]

    def locked(self, session_id: str, *, user_id: str | None = None) -> RLock:
        return self._get_session(session_id, user_id).lock

    def get_events(self, session_id: str, *, user_id: str | None = None) -> list[AgentEvent]:
        session = self._get_session(session_id, user_id)
        with session.lock:
            return [event.model_copy(deep=True) for event in session.events]

    def append_events(
        self,
        session_id: str,
        events: Iterable[AgentEvent],
        *,
        user_id: str | None = None,
    ) -> None:
        snapshot = [event.model_copy(deep=True) for event in events]
        session = self._get_session(session_id, user_id)
        with session.lock:
            session.events.extend(snapshot)
