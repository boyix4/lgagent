"""Per-run context shared by the runner, loop nodes, and tool entry points."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypedDict

from .events import AgentEvent


SessionKey = tuple[str | None, str]  # (user_id, session_id)


class RunContext(TypedDict):
    cancelled: asyncio.Event
    session_key: SessionKey
    publish: Callable[[AgentEvent], Awaitable[AgentEvent]]
