"""Per-run context shared by the runner, loop nodes, and tool entry points."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import NotRequired, TypedDict

from .events import AgentEvent


SessionKey = tuple[str | None, str]  # (user_id, session_id)


class RunContext(TypedDict):
    author: str
    round_id: str
    cancelled: asyncio.Event
    stop_children: NotRequired[bool]
    final_report: NotRequired[AgentEvent]
    ready: NotRequired[asyncio.Event]
    receive: NotRequired[Callable[[], Awaitable[AgentEvent | None]]]
    session_key: SessionKey
    publish: Callable[[AgentEvent], Awaitable[AgentEvent]]
