from asyncio import Lock
from collections.abc import Iterable
from dataclasses import dataclass, field

from .events import AgentEvent, RoundStatus


@dataclass
class _Session:
    events: list[AgentEvent] = field(default_factory=list)
    lock: Lock = field(default_factory=Lock)
    round_status: RoundStatus | None = None


class InMemorySessionService:
    def __init__(self) -> None:
        self._sessions: dict[tuple[str | None, str], _Session] = {}

    def _get_session(self, session_id: str, user_id: str | None) -> _Session:
        if not session_id.strip():
            raise ValueError("session_id must be non-empty")
        if user_id is not None and not user_id.strip():
            raise ValueError("user_id must be non-empty")
        key = (user_id, session_id)
        if key not in self._sessions:
            self._sessions[key] = _Session()
        return self._sessions[key]

    def locked(self, session_id: str, *, user_id: str | None = None) -> Lock:
        return self._get_session(session_id, user_id).lock

    def get_events(self, session_id: str, *, user_id: str | None = None) -> list[AgentEvent]:
        session = self._get_session(session_id, user_id)
        return [event.model_copy(deep=True) for event in session.events]

    def get_round_status(self, session_id: str, *, user_id: str | None = None) -> RoundStatus | None:
        return self._get_session(session_id, user_id).round_status

    def set_round_status(
        self, session_id: str, round_status: RoundStatus, *, user_id: str | None = None,
    ) -> None:
        self._get_session(session_id, user_id).round_status = round_status

    def append_events(
        self,
        session_id: str,
        events: Iterable[AgentEvent],
        *,
        user_id: str | None = None,
    ) -> None:
        session = self._get_session(session_id, user_id)
        session.events.extend([event.model_copy(deep=True) for event in events])
