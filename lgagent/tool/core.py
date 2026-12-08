"""Tool definitions shared by registration and execution."""

import asyncio
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from inspect import Parameter, isasyncgenfunction, iscoroutinefunction, isfunction, signature
import re
from typing import Any

from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import validate_call

from ..utils.context import RunContext
from ..utils.events import AgentEvent


@dataclass(frozen=True)
class Tool:
    """A model-facing schema, async entry point, and optional saved-event callback."""

    schema: dict[str, Any]
    invoke: Callable[[RunContext, dict[str, Any]], Awaitable[Any]]
    after_publish: Callable[[RunContext, AgentEvent], Awaitable[None] | None] | None = None

    def __post_init__(self) -> None:
        function = self.schema.get("function") if isinstance(self.schema, dict) else None
        if not isinstance(function, dict) or self.schema.get("type") != "function":
            raise ValueError("Tool schema must be an OpenAI function tool definition")
        name = function.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", name):
            raise ValueError(f"Invalid tool name {name!r}")
        if not callable(self.invoke):
            raise TypeError("Tool invoke must be callable")
        if self.after_publish is not None and not callable(self.after_publish):
            raise TypeError("Tool after_publish must be callable")
        object.__setattr__(self, "schema", deepcopy(self.schema))

    @property
    def name(self) -> str:
        return self.schema["function"]["name"]

    @classmethod
    def from_function(
        cls,
        function: Callable[..., Any],
        *,
        after_publish: Callable[[RunContext, AgentEvent], Awaitable[None] | None] | None = None,
        validate_arguments: bool = True,
    ) -> "Tool":
        """Run a synchronous tool off the event loop with strict argument validation."""
        if not isfunction(function) or iscoroutinefunction(function) or isasyncgenfunction(function):
            raise TypeError("Tools must be synchronous Python functions or Tool objects")
        if any(
            parameter.kind in (Parameter.POSITIONAL_ONLY, Parameter.VAR_POSITIONAL)
            for parameter in signature(function).parameters.values()
        ):
            raise TypeError(f"Tool {function.__name__!r} must accept keyword arguments")

        validated_function = validate_call(config={"strict": True})(function) if validate_arguments else function

        async def invoke(_context: RunContext, arguments: dict[str, Any]) -> Any:
            return await asyncio.to_thread(validated_function, **arguments)

        return cls(convert_to_openai_tool(function), invoke, after_publish)
