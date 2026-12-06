from collections.abc import Callable, Iterable, Mapping
from copy import deepcopy
from pathlib import Path
from types import MappingProxyType
from typing import Any

from ..tool.core import Tool
from ..tool.mcp import MCP_TOOL_SCHEMAS, MCPTools


class Agent:
    def __init__(
        self,
        name: str,
        instruction: str = "",
        tools: Iterable[Callable[..., Any] | Tool | MCPTools] = (),
        *,
        description: str = "",
        skills_dir: str | Path | None = None,
    ) -> None:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Agent name must be a non-empty string")
        self.name = name.strip()
        self.description = description
        self.instruction = instruction
        if skills_dir is not None and (
            not isinstance(skills_dir, (str, Path)) or not str(skills_dir).strip()
        ):
            raise ValueError("skills_dir must be a non-empty directory path")
        self.skills_dir = Path(skills_dir) if skills_dir is not None else None
        registered_tools: dict[str, Tool] = {}
        mcp_tools: dict[str, MCPTools] = {}
        for tool in tools:
            if isinstance(tool, MCPTools):
                if tool.name in mcp_tools:
                    raise ValueError(f"Duplicate MCP server name {tool.name!r}")
                mcp_tools[tool.name] = tool.model_copy(deep=True)
                continue
            registered = tool if isinstance(tool, Tool) else Tool.from_function(tool)
            tool_name = registered.name
            if tool_name in registered_tools:
                raise ValueError(f"Duplicate tool name {tool_name!r}")
            registered_tools[tool_name] = registered

        if mcp_tools:
            for schema in MCP_TOOL_SCHEMAS:
                if schema["function"]["name"] in registered_tools:
                    raise ValueError(f"Reserved MCP tool name {schema['function']['name']!r}")
        self.tools: Mapping[str, Tool] = MappingProxyType(registered_tools)
        self.mcp_tools: Mapping[str, MCPTools] = MappingProxyType(mcp_tools)

    @property
    def tool_schemas(self) -> list[dict[str, Any]]:
        schemas = [tool.schema for tool in self.tools.values()]
        if self.mcp_tools:
            schemas.extend(MCP_TOOL_SCHEMAS)
        return deepcopy(schemas)
