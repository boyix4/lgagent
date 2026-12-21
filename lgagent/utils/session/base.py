from abc import ABC, abstractmethod
from collections.abc import Iterable
from contextlib import AbstractAsyncContextManager

from ..context import SessionKey
from ..events import AgentEvent, RoundStatus


class BaseSessionService(ABC):
    """Async event storage; writes share the lock used for a complete round."""

    @staticmethod
    def _validate_identity(session_id: str, user_id: str | None) -> tuple[str | None, str]:
        if not session_id.strip():
            raise ValueError("session_id must be non-empty")
        if user_id is not None and not user_id.strip():
            raise ValueError("user_id must be non-empty")
        return user_id, session_id

    @abstractmethod
    async def create_child(self, parent: SessionKey, author: str) -> SessionKey:
        """Allocate an independent session under an existing parent."""

    @abstractmethod
    async def get_children(self, parent: SessionKey) -> dict[str, tuple[str, RoundStatus | None]]:
        """Map direct child authors to their session IDs and latest round statuses."""

    async def get_child(self, parent: SessionKey, author: str) -> SessionKey | None:
        child = (await self.get_children(parent)).get(author)
        return (parent[0], child[0]) if child else None

    @abstractmethod
    async def enqueue(self, child: SessionKey, event: AgentEvent) -> None:
        """Route a child report to its parent without acquiring the parent lock."""

    @abstractmethod
    async def has_reports(self, key: SessionKey) -> bool:
        """Check readiness without consuming the inbox."""

    @abstractmethod
    async def receive(self, key: SessionKey) -> AgentEvent | None:
        """Atomically consume the oldest pending report and append it to history."""

    @abstractmethod
    async def get_parent(self, key: SessionKey) -> SessionKey | None:
        """Return the immediate parent of a child session."""

    @abstractmethod
    def locked(
        self, session_id: str, *, user_id: str | None = None,
    ) -> AbstractAsyncContextManager[None]:
        """Hold the execution lock; nested writes reuse it, including child tasks."""

    @abstractmethod
    async def get_events(
        self, session_id: str, *, user_id: str | None = None,
    ) -> list[AgentEvent]:
        """Read independent event copies in append order without taking the lock."""

    @abstractmethod
    async def get_round_status(
        self, session_id: str, *, user_id: str | None = None,
    ) -> RoundStatus | None:
        """Read only the latest round's status."""

    @abstractmethod
    async def append_events(
        self, session_id: str, events: Iterable[AgentEvent], *, user_id: str | None = None,
    ) -> None:
        """Atomically append a batch, acquiring the execution lock if needed."""

    @abstractmethod
    async def set_round_status(
        self, session_id: str, round_status: RoundStatus, *,
        user_id: str | None = None, round_id: str | None = None, author: str | None = None,
    ) -> None:
        """Save status and optionally bind the executing author and round ID."""

    @abstractmethod
    async def aclose(self) -> None:
        """Close the service after all in-flight operations have ended."""
