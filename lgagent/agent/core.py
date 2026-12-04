from collections.abc import Callable, Iterable, Mapping
from copy import deepcopy
from inspect import Parameter, isasyncgenfunction, iscoroutinefunction, isfunction, signature
import re
from types import MappingProxyType
from typing import Any

from langchain_core.utils.function_calling import convert_to_openai_tool

from ..tool.mcp import MCP_TOOL_SCHEMAS, MCPTools


class Agent:
    def __init__(
        self,
        name: str,
        instruction: str = "",
        tools: Iterable[Callable[..., Any] | MCPTools] = (),
        *,
        description: str = "",
    ) -> None:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Agent name must be a non-empty string")
        self.name = name.strip()
        self.description = description
        self.instruction = instruction
        registered_tools: dict[str, Callable[..., Any]] = {}
        mcp_tools: dict[str, MCPTools] = {}
        self._tool_schemas: list[dict[str, Any]] = []
        for tool in tools:
            if isinstance(tool, MCPTools):
                if tool.name in mcp_tools:
                    raise ValueError(f"Duplicate MCP server name {tool.name!r}")
                mcp_tools[tool.name] = tool.model_copy(deep=True)
                continue
            if not isfunction(tool) or iscoroutinefunction(tool) or isasyncgenfunction(tool):
                raise TypeError("Tools must be synchronous Python functions")
            if any(
                parameter.kind in (Parameter.POSITIONAL_ONLY, Parameter.VAR_POSITIONAL)
                for parameter in signature(tool).parameters.values()
            ):
                raise TypeError(f"Tool {tool.__name__!r} must accept keyword arguments")

            schema = convert_to_openai_tool(tool)
            tool_name = schema["function"]["name"]
            if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", tool_name):
                raise ValueError(f"Invalid tool name {tool_name!r}")
            if tool_name in registered_tools:
                raise ValueError(f"Duplicate tool name {tool_name!r}")
            registered_tools[tool_name] = tool
            self._tool_schemas.append(schema)

        if mcp_tools:
            for schema in MCP_TOOL_SCHEMAS:
                if schema["function"]["name"] in registered_tools:
                    raise ValueError(f"Reserved MCP tool name {schema['function']['name']!r}")
            self._tool_schemas.extend(deepcopy(MCP_TOOL_SCHEMAS))
        self.tools: Mapping[str, Callable[..., Any]] = MappingProxyType(registered_tools)
        self.mcp_tools: Mapping[str, MCPTools] = MappingProxyType(mcp_tools)

    @property
    def tool_schemas(self) -> list[dict[str, Any]]:
        return deepcopy(self._tool_schemas)
