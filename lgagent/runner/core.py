import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing
from uuid import uuid4

from ..agent import Agent
from ..loop import AgentLoop
from ..utils.config import RunnerConfig
from ..utils.events import AgentEvent, AssistantContent, RoundStatus, UserContent, pending_tool_calls
from ..utils.session import InMemorySessionService


class Runner:
    def __init__(
        self,
        agent: Agent,
        config: RunnerConfig | None = None,
        session_service: InMemorySessionService | None = None,
    ) -> None:
        self.agent = agent
        self.config = config if config is not None else RunnerConfig.from_file()
        self.session_service = (
            session_service if session_service is not None else InMemorySessionService()
        )
        self._loop = AgentLoop(self.agent, self.config)
        self._active: dict[tuple[str | None, str], asyncio.Event] = {}

    def cancel(self, session_id: str, *, user_id: str | None = None) -> None:
        """Request that the active run stop. Keep consuming run() until it ends."""
        cancelled = self._active.get((user_id, session_id))
        if cancelled is not None:
            cancelled.set()

    async def run(
        self,
        session_id: str,
        message: str | AgentEvent | None = None,
        *,
        user_id: str | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """Stream generated events. Omit message to resume an unfinished round."""
        if isinstance(message, str):
            message = AgentEvent(role="user", content=UserContent(text=message))
        if message is not None and (message.role != "user" or message.partial):
            raise ValueError("Runner.run accepts a complete user event as its input message")

        cancelled = asyncio.Event()
        queue: asyncio.Queue[AgentEvent | None] = asyncio.Queue()
        task = asyncio.create_task(self._run(session_id, message, user_id, cancelled, queue))
        try:
            while (event := await queue.get()) is not None:
                yield event.model_copy(deep=True)
        finally:
            cancelled.set()
            await asyncio.shield(task)

    async def _run(
        self,
        session_id: str,
        message: AgentEvent | None,
        user_id: str | None,
        cancelled: asyncio.Event,
        queue: asyncio.Queue[AgentEvent | None],
    ) -> None:
        service = self.session_service
        round_id = uuid4().hex
        content = AssistantContent()

        def publish(event: AgentEvent) -> AgentEvent:
            nonlocal content
            event = event.model_copy(update={"round_id": round_id})
            if event.partial:
                assert isinstance(event.content, AssistantContent)
                content = content.append_delta(event.content)
            else:
                service.append_events(session_id, [event], user_id=user_id)
                content = AssistantContent()
            return event

        try:
            async with service.locked(session_id, user_id=user_id):
                history = service.get_events(session_id, user_id=user_id)
                previous = service.get_round_status(session_id, user_id=user_id)
                if message is None:
                    if not history or previous in ("completed", "cancelled"):
                        return
                else:
                    if pending_tool_calls(history):
                        raise ValueError("Resume the unfinished round by omitting the message")
                    service.append_events(session_id, [message], user_id=user_id)
                    history.append(message)

                key = (user_id, session_id)
                self._active[key] = cancelled
                round_status: RoundStatus = "failed"
                try:
                    async with aclosing(self._loop.stream(
                        history, cancelled=cancelled, publish=publish,
                    )) as events:
                        async for event in events:
                            queue.put_nowait(event)
                    round_status = "cancelled" if cancelled.is_set() else "completed"
                finally:
                    try:
                        if content.text or content.think or content.tool_call:
                            service.append_events(session_id, [AgentEvent(
                                role="assistant", content=content, partial=True,
                                round_id=round_id, status=round_status,
                            )], user_id=user_id)
                    except Exception:
                        round_status = "failed"
                        raise
                    finally:
                        service.set_round_status(session_id, round_status, user_id=user_id)
                        del self._active[key]
        finally:
            queue.put_nowait(None)
