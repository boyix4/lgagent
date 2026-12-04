import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing
from uuid import uuid4

from ..agent import Agent
from ..loop import AgentLoop
from ..tool.mcp import MCPManager
from ..utils.config import RunnerConfig
from ..utils.events import (
    AgentEvent, AssistantContent, RoundStatus, ToolContent, UserContent, pending_tool_calls,
)
from ..utils.session import BaseSessionService, InMemorySessionService


class Runner:
    def __init__(
        self,
        agent: Agent,
        config: RunnerConfig | None = None,
        session_service: BaseSessionService | None = None,
    ) -> None:
        self.agent = agent
        self.config = config if config is not None else RunnerConfig.from_file()
        self.session_service = (
            session_service if session_service is not None else InMemorySessionService()
        )
        self._owns_session_service = session_service is None
        self._loop = AgentLoop(self.agent, self.config)
        self._active: dict[tuple[str | None, str], asyncio.Event] = {}
        self.mcp = MCPManager(self.agent.mcp_tools.values())
        self._tasks: set[asyncio.Task[None]] = set()
        self._closed = False

    async def __aenter__(self) -> "Runner":
        if self._closed:
            raise RuntimeError("Runner is closed")
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Finish active runs, close MCP connections, and release owned session storage."""
        self._closed = True
        for cancelled in self._active.values():
            cancelled.set()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        try:
            await self.mcp.aclose()
        finally:
            if self._owns_session_service:
                await self.session_service.aclose()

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
        if self._closed:
            raise RuntimeError("Runner is closed")
        if isinstance(message, str):
            message = AgentEvent(author=self.agent.name, role="user", content=UserContent(text=message))
        if message is not None and (message.role != "user" or message.partial):
            raise ValueError("Runner.run accepts a complete user event as its input message")
        if message is not None and message.author != self.agent.name:
            raise ValueError("Input event author must match the runner's agent name")

        cancelled = asyncio.Event()
        queue: asyncio.Queue[AgentEvent | None] = asyncio.Queue()
        task = asyncio.create_task(self._run(session_id, message, user_id, cancelled, queue))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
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
        final_answer_saved = False

        async def publish(event: AgentEvent) -> AgentEvent:
            nonlocal content, final_answer_saved
            event = event.model_copy(update={"round_id": round_id})
            if event.partial:
                assert isinstance(event.content, AssistantContent)
                content = content.append_delta(event.content)
            else:
                await service.append_events(session_id, [event], user_id=user_id)
                content = AssistantContent()
                if isinstance(event.content, AssistantContent) and not event.content.tool_call:
                    final_answer_saved = True
            return event

        async def finish_round(round_status: RoundStatus) -> None:
            try:
                if content.text or content.think or content.tool_call:
                    await service.append_events(session_id, [AgentEvent(
                        author=self.agent.name, role="assistant", content=content, partial=True,
                        round_id=round_id, status=round_status,
                    )], user_id=user_id)
            except Exception as error:
                try:
                    await service.set_round_status(session_id, "failed", user_id=user_id)
                except Exception as status_error:
                    error.add_note(f"Saving failed status also failed: {status_error}")
                raise
            await service.set_round_status(session_id, round_status, user_id=user_id)

        try:
            async with service.locked(session_id, user_id=user_id):
                history = await service.get_events(session_id, user_id=user_id)
                previous = await service.get_round_status(session_id, user_id=user_id)
                if message is None:
                    if not history or previous in ("completed", "cancelled"):
                        return
                key = (user_id, session_id)
                self._active[key] = cancelled
                if self._closed:
                    cancelled.set()
                try:
                    await service.set_round_status(
                        session_id, "running", user_id=user_id, round_id=round_id,
                    )
                    try:
                        # Old requests may have run before the process lost their results.
                        # Pair them before entering the graph so they cannot be replayed.
                        missing = pending_tool_calls(history)
                        if missing:
                            request = next(event for event in reversed(history)
                                           if not event.partial and event.role == "assistant")
                            recovered = [AgentEvent(
                                author=request.author, role="tool", round_id=request.round_id,
                                content=ToolContent(**call.model_dump(), result={
                                    "error": "execution_outcome_unknown",
                                    "message": "The tool may have executed, but its result was not saved.",
                                }),
                            ) for call in missing]
                            await service.append_events(session_id, recovered, user_id=user_id)
                            history.extend(recovered)
                        if message is not None:
                            message = message.model_copy(update={"round_id": round_id}, deep=True)
                            await service.append_events(session_id, [message], user_id=user_id)
                            history.append(message)

                        async with aclosing(self._loop.stream(
                            history, cancelled=cancelled, publish=publish,
                            mcp=self.mcp, session_key=key,
                        )) as events:
                            async for event in events:
                                queue.put_nowait(event)
                    except BaseException as error:
                        try:
                            await finish_round("failed")
                        except Exception as cleanup_error:
                            error.add_note(f"Session cleanup also failed: {cleanup_error}")
                        raise
                    else:
                        await finish_round(
                            "cancelled" if cancelled.is_set() and not final_answer_saved
                            else "completed"
                        )
                finally:
                    del self._active[key]
        finally:
            queue.put_nowait(None)
