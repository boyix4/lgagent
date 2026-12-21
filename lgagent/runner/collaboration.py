"""Collaboration tools and transient worker state."""

import asyncio
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

from ..tool.core import Tool
from ..utils.context import RunContext, SessionKey
from ..utils.events import AgentEvent, AssistantContent, ToolContent

if TYPE_CHECKING:
    from .core import Runner


@dataclass
class Worker:
    parent: SessionKey
    tasks: deque[str] = field(default_factory=deque)
    cancelled: asyncio.Event = field(default_factory=asyncio.Event)


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_min_length=1, str_strip_whitespace=True)


class Spawn(Arguments):
    author: str
    task: str


class Followup(Arguments):
    session_id: str
    task: str


class Wait(Arguments):
    timeout_seconds: float = Field(default=30, gt=0, allow_inf_nan=False)


class Send(Arguments):
    message: str


def collaboration_tools(runner: "Runner", *, child: bool) -> list[Tool]:
    service = runner.session_service

    async def spawn(context: RunContext, args: dict) -> dict:
        request = Spawn.model_validate(args)
        author = request.author
        if author not in runner.subagents:
            raise ValueError("Unknown agent")
        parent = context["session_key"]
        existing = (await service.get_children(parent)).get(author)
        if existing:
            sid, status = existing
            if (parent[0], sid) in runner._workers:
                status = "running"
            if status is not None:
                return {"session_id": sid, "status": status, "existing": True}
        # An unused session can remain after a failed acceptance write.
        key = await service.create_child(parent, author)
        return {"author": author, "session_id": key[1], "status": "queued"}

    async def followup(context: RunContext, args: dict) -> dict:
        request = Followup.model_validate(args)
        children = await service.get_children(context["session_key"])
        for author, (sid, _) in children.items():
            if sid == request.session_id and author in runner.subagents:
                return {"author": author, "session_id": sid, "status": "queued"}
        raise ValueError("Unknown child session")

    async def list_agents(context: RunContext, args: dict) -> dict:
        Arguments.model_validate(args)
        parent = context["session_key"]
        children = await service.get_children(parent)
        return {"agents": [
            {"author": author, "session_id": sid,
             "status": "running" if (parent[0], sid) in runner._workers else status}
            for author, (sid, status) in children.items()
        ]}

    async def wait(context: RunContext, args: dict) -> dict:
        timeout = Wait.model_validate(args).timeout_seconds
        deadline = asyncio.get_running_loop().time() + timeout
        ready = context["ready"]
        while not context["cancelled"].is_set():
            ready.clear()
            if await service.has_reports(context["session_key"]):
                return {"status": "ready"}
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return {"status": "timeout"}
            # Local workers signal immediately. Recheck for writes from other runners.
            try:
                await asyncio.wait_for(ready.wait(), min(remaining, 1))
            except TimeoutError:
                pass
        return {"status": "cancelled"}

    async def send(context: RunContext, args: dict) -> dict:
        request = Send.model_validate(args)
        context["final_report"] = AgentEvent(
            role="assistant", author=context["author"], round_id=context["round_id"],
            content=AssistantContent(text=request.message),
        )
        return {"status": "sent"}

    async def saved(context: RunContext, event: AgentEvent) -> None:
        content = event.content
        assert isinstance(content, ToolContent)
        result = content.result
        if not isinstance(result, dict) or "error" in result or result.get("existing"):
            return
        key = context["session_key"]
        args = content.arguments
        assert isinstance(args, dict)
        task = args["task"].strip()
        runner._schedule(key, (key[0], result["session_id"]), result["author"], task)

    if child:
        definitions = [
            ("send_message", "Ask the parent a question and end this round. Final answers are sent automatically.",
             Send, send),
        ]
    else:
        catalog = ", ".join(f"{a.name} ({a.description})" for a in runner.subagents.values())
        definitions = [
            ("spawn_agent", f"Start one worker asynchronously per agent. Available: {catalog}",
             Spawn, spawn),
            ("followup_task", "Queue another task or answer a question in a child session.",
             Followup, followup),
            ("wait_agent", "After your own work, wait for any child report or timeout. "
             "On timeout, use list_agents to decide whether to wait again.", Wait, wait),
            ("list_agents", "List this session's children and their latest status.", Arguments, list_agents),
        ]
    return [
        Tool({"type": "function", "function": {
            "name": name, "description": description, "parameters": model.model_json_schema(),
        }}, invoke, saved if model in (Spawn, Followup) else None)
        for name, description, model, invoke in definitions
    ]
