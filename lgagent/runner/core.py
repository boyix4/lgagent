import asyncio
from collections.abc import AsyncIterator, Iterable
from contextlib import aclosing
from contextvars import Context
from copy import deepcopy
import logging
from pathlib import Path
from uuid import uuid4

from ..agent import Agent
from ..loop import AgentLoop
from ..skill import discover_skills
from ..tool.bash import bash_tool
from ..tool.core import Tool
from ..tool.files import file_tools
from ..tool.mcp import MCPManager
from ..utils.config import RunnerConfig
from ..utils.context import RunContext, SessionKey
from ..utils.events import (
    AgentEvent, AssistantContent, RoundStatus, UserContent, pending_tool_calls,
)
from ..utils.session import BaseSessionService, InMemorySessionService
from ..utils.workspace import Workspace
from .collaboration import Worker, collaboration_tools


class Runner:
    def __init__(
        self,
        agent: Agent,
        config: RunnerConfig | None = None,
        session_service: BaseSessionService | None = None,
        *,
        subagents: Iterable[Agent] = (),
        workspace: str | Path | None = None,
    ) -> None:
        self.agent = agent
        self.config = config if config is not None else RunnerConfig.from_file()
        self.subagents: dict[str, Agent] = {}
        for child in subagents:
            if child.name == agent.name or child.name in self.subagents:
                raise ValueError(f"Duplicate agent author {child.name!r}")
            self.subagents[child.name] = child
        self.workspace = (
            Workspace(workspace, max_file_bytes=self.config.files.max_file_bytes)
            if workspace is not None else None
        )
        self.session_service = (
            session_service if session_service is not None else InMemorySessionService()
        )
        self._owns_session_service = session_service is None
        self._workers: dict[SessionKey, Worker] = {}
        self._active: dict[SessionKey, RunContext] = {}
        self._tasks: set[asyncio.Task] = set()
        self._closed = False
        self._managers: list[MCPManager] = []
        self._loops = {a.name: self._build_loop(a) for a in (agent, *self.subagents.values())}

    def _build_loop(self, agent: Agent) -> AgentLoop:
        if agent.skills_dir is not None and self.workspace is None:
            raise ValueError("skills_dir requires workspace")
        skills = discover_skills(self.workspace, agent.skills_dir) if agent.skills_dir else ()
        mcp = MCPManager(agent.mcp_tools.values())
        self._managers.append(mcp)
        tools = list(agent.tools.values())
        if agent.mcp_tools:
            tools.extend(mcp.tools())
        if self.subagents:
            tools.extend(collaboration_tools(self, child=agent is not self.agent))
        if self.workspace is not None:
            # file_tools already applies strict validation.
            tools.extend(
                Tool.from_function(tool, validate_arguments=False)
                for tool in file_tools(self.workspace).values()
            )
            tools.append(bash_tool(self.workspace, self.config.bash, self.config.sandbox))
        registered = {}
        for tool in tools:
            if tool.name in registered:
                raise ValueError(f"Tool name conflict: {tool.name!r}")
            registered[tool.name] = tool
        if agent is self.agent:
            self.mcp, self.skills, self._tools = mcp, skills, registered
        return AgentLoop(
            agent, self.config, registered,
            workspace_enabled=self.workspace is not None, skills=skills,
            subagent_authors=frozenset(self.subagents) if agent is self.agent else frozenset(),
        )

    @property
    def tool_schemas(self) -> list[dict]:
        return deepcopy([tool.schema for tool in self._tools.values()])

    async def __aenter__(self) -> "Runner":
        if self._closed:
            raise RuntimeError("Runner is closed")
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Finish active runs, close MCP connections, and release owned session storage."""
        self._closed = True
        self._stop_children()
        for user_id, session_id in self._active:
            self.cancel(session_id, user_id=user_id)
        await asyncio.gather(*self._tasks, return_exceptions=True)
        try:
            await asyncio.gather(*(manager.aclose() for manager in self._managers))
        finally:
            if self._owns_session_service:
                await self.session_service.aclose()

    def current_round(self, session_id: str, *, user_id: str | None = None) -> str | None:
        context = self._active.get((user_id, session_id))
        return context["round_id"] if context else None

    def cancel(
        self, session_id: str, *, user_id: str | None = None,
        round_id: str | None = None, include_children: bool = False,
    ) -> None:
        """Stop the current execution, optionally matching a previously captured round."""
        key = (user_id, session_id)
        context = self._active.get(key)
        if round_id is not None and (context is None or context["round_id"] != round_id):
            return
        if include_children:
            if context:
                context["stop_children"] = True
            self._stop_children(key)
        if context:
            context["cancelled"].set()
            if "ready" in context:
                context["ready"].set()

    def _stop_children(self, parent: SessionKey | None = None) -> None:
        for worker in self._workers.values():
            if parent is None or worker.parent == parent:
                worker.tasks.clear()
                worker.cancelled.set()

    async def _report(self, child: SessionKey, parent: SessionKey, event: AgentEvent) -> None:
        await self.session_service.enqueue(child, event)
        context = self._active.get(parent)
        if context and "ready" in context:
            context["ready"].set()

    def _schedule(self, parent: SessionKey, key: SessionKey, author: str, task: str) -> None:
        if self._closed or self._active[parent].get("stop_children"):
            return
        if key in self._workers:
            self._workers[key].tasks.append(task)
            return
        worker = Worker(parent)
        worker.tasks.append(task)
        self._workers[key] = worker
        # Never inherit the parent session's lock or database connection.
        job = asyncio.create_task(self._work(key, author, worker), context=Context())
        self._tasks.add(job)
        job.add_done_callback(self._tasks.discard)

    async def _work(self, key: SessionKey, author: str, worker: Worker) -> None:
        try:
            while worker.tasks:
                worker.cancelled = asyncio.Event()
                round_id = uuid4().hex
                message = AgentEvent(author=self.agent.name, role="user",
                                     content=UserContent(text=worker.tasks.popleft()))
                try:
                    report = await self._run(
                        key, message, worker.cancelled, round_id,
                        author=author, parent=worker.parent,
                    )
                except Exception as error:
                    report = AgentEvent(
                        author=author, role="assistant", round_id=round_id, status="failed",
                        content=AssistantContent(text=f"Task failed ({type(error).__name__})"),
                    )
                if report is None:
                    if not worker.cancelled.is_set():
                        continue
                    report = AgentEvent(
                        author=author, role="assistant", round_id=round_id, status="cancelled",
                        content=AssistantContent(text="Task cancelled"),
                    )
                try:
                    await self._report(key, worker.parent, report)
                except Exception:
                    # Retrying an uncertain commit could duplicate a report.
                    logging.getLogger(__name__).exception(
                        "Failed to enqueue report from %s for round %s", author, round_id,
                    )
        finally:
            del self._workers[key]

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
            message = AgentEvent(author="user", role="user", content=UserContent(text=message))
        if message is not None and (message.role != "user" or message.partial):
            raise ValueError("Runner.run accepts a complete user event as its input message")

        cancelled = asyncio.Event()
        queue: asyncio.Queue[AgentEvent | None] = asyncio.Queue()
        task = asyncio.create_task(self._run(
            (user_id, session_id), message, cancelled, uuid4().hex, author=self.agent.name, queue=queue,
        ))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(lambda _: queue.put_nowait(None))
        try:
            while (event := await queue.get()) is not None:
                yield event.model_copy(deep=True)
        finally:
            cancelled.set()
            await asyncio.shield(task)

    async def _prepare_history(
        self, key: SessionKey, history: list[AgentEvent], message: AgentEvent | None,
        round_id: str, *, sender: str, subagent_authors: frozenset[str],
    ) -> None:
        user_id, session_id = key
        # Old requests may have run before the process lost their results.
        # Pair them before entering the graph so they cannot be replayed.
        missing = pending_tool_calls(history, subagent_authors)
        if missing:
            request = next(event for event in reversed(history)
                           if not event.partial and isinstance(event.content, AssistantContent)
                           and event.content.tool_call)
            recovered = [AgentEvent.from_tool_result(
                call, {
                    "error": "execution_outcome_unknown",
                    "message": "The tool may have executed, but its result was not saved.",
                }, round_id=request.round_id,
            ) for call in missing]
            await self.session_service.append_events(session_id, recovered, user_id=user_id)
            history.extend(recovered)
        if message is not None:
            message = message.model_copy(update={"author": sender, "round_id": round_id}, deep=True)
            await self.session_service.append_events(session_id, [message], user_id=user_id)
            history.append(message)

    async def _run(
        self, key: SessionKey, message: AgentEvent | None, cancelled: asyncio.Event,
        round_id: str, *, author: str, parent: SessionKey | None = None,
        queue: asyncio.Queue[AgentEvent | None] | None = None,
    ) -> AgentEvent | None:
        user_id, session_id = key
        service = self.session_service
        content = AssistantContent()
        answer = None
        loop = self._loops[author]

        async def publish(event: AgentEvent | None = None) -> AgentEvent | None:
            nonlocal content, answer
            if event is None:
                # The service commits consumption and history append together.
                return await service.receive(key)
            event = event.model_copy(update={"round_id": round_id})
            if event.partial:
                assert isinstance(event.content, AssistantContent)
                content = content.append_delta(event.content)
            else:
                await service.append_events(session_id, [event], user_id=user_id)
                content = AssistantContent()
                if isinstance(event.content, AssistantContent) and not event.content.tool_call:
                    answer = event
            return event

        async def finish_round(round_status: RoundStatus) -> None:
            try:
                if content.text or content.think or content.tool_call:
                    await service.append_events(session_id, [AgentEvent(
                        author=author, role="assistant", content=content, partial=True,
                        round_id=round_id, status=round_status,
                    )], user_id=user_id)
            except Exception as error:
                try:
                    await service.set_round_status(session_id, "failed", user_id=user_id)
                except Exception as status_error:
                    error.add_note(f"Saving failed status also failed: {status_error}")
                raise
            await service.set_round_status(session_id, round_status, user_id=user_id)

        async with service.locked(session_id, user_id=user_id):
            if await service.get_parent(key) != parent:
                raise ValueError("Session does not belong to this parent")
            history = await service.get_events(session_id, user_id=user_id)
            previous = await service.get_round_status(session_id, user_id=user_id)
            if message is None and (not history or previous in ("completed", "cancelled")):
                return None
            context = RunContext(
                author=author, round_id=round_id, cancelled=cancelled,
                session_key=key, publish=publish,
            )
            if parent is None and loop.subagent_authors:
                context["ready"] = asyncio.Event()
                context["receive"] = publish
            self._active[key] = context
            if self._closed:
                cancelled.set()
            try:
                await service.set_round_status(
                    session_id, "running", user_id=user_id, round_id=round_id, author=author,
                )
                try:
                    await self._prepare_history(
                        key, history, message, round_id,
                        sender=self.agent.name if parent else "user",
                        subagent_authors=loop.subagent_authors,
                    )
                    async with aclosing(loop.stream(history, context=context)) as events:
                        async for event in events:
                            if queue is not None:
                                queue.put_nowait(event)
                except BaseException as error:
                    try:
                        await finish_round("failed")
                    except Exception as cleanup_error:
                        error.add_note(f"Session cleanup also failed: {cleanup_error}")
                    raise
                else:
                    answer = context.get("final_report", answer)
                    await finish_round(
                        "cancelled" if cancelled.is_set() and answer is None else "completed"
                    )
            finally:
                del self._active[key]
        return answer
