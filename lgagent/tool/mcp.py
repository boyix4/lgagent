"""MCP configuration and a Runner-owned runtime with session-scoped connections."""

import asyncio
from collections.abc import Callable, Iterable
from contextlib import AsyncExitStack
from copy import deepcopy
from datetime import timedelta
from functools import partial
from http import HTTPStatus
import re
from time import monotonic
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..utils.context import RunContext, SessionKey
from ..utils.events import AgentEvent, ToolContent
from .core import Tool


MCP_TOOL_SCHEMAS = (
    {
        "type": "function",
        "function": {
            "name": "discover_mcp_tools",
            "description": (
                "Find MCP tool summaries by server and keywords. Returns only names and descriptions. "
                "Select relevant tools, then use load_mcp_tools to load their complete definitions. "
                "Use an empty query to browse. If has_more is true and you need more tools, "
                "call again with offset=next_offset and the same server and query. "
                "Start at offset 0 when changing the server or query."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "server": {"type": "string"},
                    "query": {"type": "string", "default": ""},
                    "limit": {"type": "integer", "minimum": 1, "default": 20},
                    "offset": {"type": "integer", "minimum": 0, "default": 0},
                },
                "required": ["server"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "load_mcp_tools",
            "description": (
                "Load complete definitions for selected MCP tools using their exact original names. "
                "Returns all requested tools, including inputSchema and optional outputSchema, "
                "in one result without pagination. Reuse these definitions in later turns."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "server": {"type": "string"},
                    "tools": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1},
                        "minItems": 1,
                    },
                },
                "required": ["server", "tools"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "call_mcp_tool",
            "description": (
                "Execute an MCP tool whose complete definition was loaded with load_mcp_tools. "
                "Use its inputSchema to construct arguments. "
                "Supply the server, original tool name, and argument object."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "server": {"type": "string"},
                    "tool": {"type": "string"},
                    "arguments": {"type": "object", "additionalProperties": True},
                },
                "required": ["server", "tool", "arguments"],
                "additionalProperties": False,
            },
        },
    },
)


class MCPTools(BaseModel):
    """One MCP server. Construction performs no I/O; pass instances to Agent.tools."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    name: str
    description: str
    transport: Literal["stdio", "streamable_http"] = "streamable_http"
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict, repr=False)
    command: str | None = None
    args: tuple[str, ...] = ()
    env: dict[str, str] | None = Field(default=None, repr=False)
    cwd: str | None = None
    timeout_seconds: float = Field(default=30, gt=0, allow_inf_nan=False)
    catalog_ttl_seconds: float = Field(default=300, ge=0, allow_inf_nan=False)
    discovery_limit: int = Field(default=20, ge=1)

    @field_validator("name", "description")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("MCP server name and description must be non-empty")
        return value.strip()

    @model_validator(mode="after")
    def check_transport(self) -> Self:
        if self.transport == "stdio":
            if not self.command or not self.command.strip():
                raise ValueError("stdio requires a non-empty command")
            if self.url is not None or self.headers:
                raise ValueError("stdio does not accept url or headers")
        else:
            if not self.url or not self.url.startswith(("http://", "https://")):
                raise ValueError("streamable_http requires an HTTP(S) url")
            if self.command is not None or self.args or self.env is not None or self.cwd is not None:
                raise ValueError("streamable_http does not accept command, args, env, or cwd")
        return self


class _Connection:
    """Enter and exit the SDK's AnyIO contexts in the same long-lived owner task."""

    def __init__(self, config: MCPTools, invalidate: Callable[[], None]) -> None:
        self.ready: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self.stop = asyncio.Event()
        self.task = asyncio.create_task(self._serve(config, invalidate))

    async def _serve(self, config: MCPTools, invalidate: Callable[[], None]) -> None:
        try:
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client
            from mcp.client.streamable_http import streamable_http_client
            from mcp.types import ServerNotification, ToolListChangedNotification

            async def on_message(message: Any) -> None:
                if isinstance(message, ServerNotification) and isinstance(
                    message.root, ToolListChangedNotification,
                ):
                    invalidate()

            async with AsyncExitStack() as stack:
                if config.transport == "stdio":
                    transport = stdio_client(StdioServerParameters(
                        command=config.command, args=list(config.args), env=config.env, cwd=config.cwd,
                    ))
                else:
                    import httpx

                    client = await stack.enter_async_context(httpx.AsyncClient(
                        headers=config.headers, timeout=config.timeout_seconds,
                    ))
                    transport = streamable_http_client(config.url, http_client=client)
                streams = await stack.enter_async_context(transport)
                session = await stack.enter_async_context(ClientSession(
                    streams[0], streams[1],
                    read_timeout_seconds=timedelta(seconds=config.timeout_seconds),
                    message_handler=on_message,
                ))
                await asyncio.wait_for(session.initialize(), config.timeout_seconds)
                self.ready.set_result(session)
                await self.stop.wait()
        except BaseException as error:
            if not self.ready.done():
                if isinstance(error, ModuleNotFoundError) and error.name == "mcp":
                    error = RuntimeError('Install MCP support with: pip install -e ".[mcp]"')
                self.ready.set_exception(error)
            else:
                raise

    async def aclose(self) -> None:
        self.stop.set()
        await self.task
        # Retrieve initialization errors even if the requesting task was cancelled.
        if self.ready.done() and not self.ready.cancelled():
            self.ready.exception()


class MCPManager:
    """Cache server catalogs and retain loaded definitions per conversation."""

    def __init__(self, servers: Iterable[MCPTools]) -> None:
        self._servers = {server.name: server for server in servers}
        self._connections: dict[tuple[SessionKey, str], _Connection] = {}
        self._catalogs: dict[str, tuple[float, dict[str, dict[str, Any]]]] = {}
        self._catalog_locks = {name: asyncio.Lock() for name in self._servers}
        self._versions = {name: 0 for name in self._servers}
        self._loaded: dict[SessionKey, dict[tuple[str, str], dict[str, Any]]] = {}
        self._closed = False

    def tools(self) -> tuple[Tool, ...]:
        """Bind the fixed entry points and commit loaded definitions after saving."""
        async def invoke(
            context: RunContext, arguments: dict[str, Any], *, name: str,
        ) -> Any:
            return await self.execute(context["session_key"], name, arguments)

        def after_publish(context: RunContext, event: AgentEvent) -> None:
            assert isinstance(event.content, ToolContent)
            result = event.content.result
            if isinstance(result, dict) and "error" not in result and "tools" in result:
                self.remember_loaded(context["session_key"], result)

        return tuple(
            Tool(
                schema=deepcopy(schema),
                invoke=partial(invoke, name=schema["function"]["name"]),
                after_publish=(
                    after_publish if schema["function"]["name"] == "load_mcp_tools" else None
                ),
            )
            for schema in MCP_TOOL_SCHEMAS
        )

    def _invalidate(self, server: str) -> None:
        self._catalogs.pop(server, None)
        self._versions[server] += 1

    async def _session(self, key: SessionKey, server: str) -> Any:
        if self._closed:
            raise RuntimeError("MCPManager is closed")
        connection_key = (key, server)
        connection = self._connections.get(connection_key)
        if connection is not None and connection.task.done():
            del self._connections[connection_key]
            self._invalidate(server)
            await connection.aclose()
            connection = None
        if connection is None:
            connection = _Connection(self._servers[server], lambda: self._invalidate(server))
            self._connections[connection_key] = connection
        return await asyncio.shield(connection.ready)

    async def _catalog(self, key: SessionKey, server: str) -> dict[str, dict[str, Any]]:
        config = self._servers[server]
        async with self._catalog_locks[server]:
            cached = self._catalogs.get(server)
            if cached is not None and monotonic() - cached[0] < config.catalog_ttl_seconds:
                return cached[1]
            session = await self._session(key, server)
            version = self._versions[server]
            tools: dict[str, dict[str, Any]] = {}
            cursor = None
            cursors: set[str] = set()
            async with asyncio.timeout(config.timeout_seconds):
                while True:
                    page = await session.list_tools(cursor=cursor)
                    for tool in page.tools:
                        if tool.name in tools:
                            raise ValueError(f"Duplicate MCP tool name {tool.name!r}")
                        tools[tool.name] = tool.model_dump(
                            mode="json", exclude_none=True,
                            include={"name", "description", "inputSchema", "outputSchema"},
                        )
                    cursor = page.nextCursor
                    if cursor is None:
                        break
                    if cursor in cursors:
                        raise ValueError("MCP server returned a repeated tools/list cursor")
                    cursors.add(cursor)
            if self._versions[server] != version:
                raise ValueError("MCP directory changed while loading; retry the request")
            self._catalogs[server] = (monotonic(), tools)
            return tools

    async def execute(self, key: SessionKey, name: str, arguments: dict[str, Any]) -> Any:
        """Dispatch the fixed model-facing tools; never replay a remote call."""
        if self._closed:
            raise RuntimeError("MCPManager is closed")
        from jsonschema import validate
        from referencing import Registry

        schema = next(schema for schema in MCP_TOOL_SCHEMAS if schema["function"]["name"] == name)
        validate(arguments, schema["function"]["parameters"], registry=Registry())
        server = arguments["server"]
        if server not in self._servers:
            raise ValueError(f"Unknown MCP server {server!r}")
        if name == "discover_mcp_tools":
            return await self._discover(key, **arguments)
        if name == "load_mcp_tools":
            return await self._load(key, **arguments)
        return await self._call(key, **arguments)

    async def _discover(
        self, key: SessionKey, server: str, query: str = "", limit: int = 20, offset: int = 0,
    ) -> dict[str, Any]:
        catalog = await self._catalog(key, server)
        terms = re.findall(r"\w+", query.casefold())
        matches = []
        for tool in catalog.values():
            text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", tool["name"])
            text = f"{tool['name']} {text.replace('_', ' ')} {tool.get('description', '')}".casefold()
            score = sum(term in text for term in terms)
            if score or not terms:
                matches.append((score, tool))
        matches.sort(key=lambda item: (-item[0], item[1]["name"]))
        limit = min(limit, self._servers[server].discovery_limit)
        page = matches[offset:offset + limit]
        next_offset = offset + len(page)
        has_more = next_offset < len(matches)
        return {
            "server": server,
            "tools": [
                {"name": tool["name"], "description": tool.get("description", "")}
                for _, tool in page
            ],
            "has_more": has_more,
            "next_offset": next_offset if has_more else None,
        }

    async def _load(self, key: SessionKey, server: str, tools: list[str]) -> dict[str, Any]:
        catalog = await self._catalog(key, server)
        names = list(dict.fromkeys(tools))
        missing = [name for name in names if name not in catalog]
        if missing:
            return {
                "error": "tool_not_found",
                "message": "Some tools are unavailable. Use discover_mcp_tools to find available tools.",
                "server": server,
                "missing_tools": missing,
            }
        return {"server": server, "tools": deepcopy([catalog[name] for name in names])}

    async def _call(
        self, key: SessionKey, server: str, tool: str, arguments: dict[str, Any],
    ) -> dict[str, Any]:
        from jsonschema import validate
        from mcp.shared.exceptions import McpError
        from mcp.types import (
            CONNECTION_CLOSED, CallToolRequest, CallToolRequestParams, CallToolResult, ClientRequest,
        )
        from referencing import Registry

        known = self._loaded.get(key, {}).get((server, tool))
        if known is None:
            return {"error": "tool_not_loaded", "message": "Load this tool with load_mcp_tools before calling it."}
        session = await self._session(key, server)
        catalog = await self._catalog(key, server)
        if catalog.get(tool) != known:
            self._loaded[key].pop((server, tool), None)
            return {"error": "tool_definition_changed", "message": "Reload this tool with load_mcp_tools."}
        validate(arguments, known["inputSchema"], registry=Registry())
        try:
            async with asyncio.timeout(self._servers[server].timeout_seconds):
                # The SDK's call_tool helper can re-list tools and uses a separate
                # connection-local schema cache. Use our shared catalog for validation.
                response = await session.send_request(
                    ClientRequest(CallToolRequest(params=CallToolRequestParams(name=tool, arguments=arguments))),
                    CallToolResult,
                )
                if not response.isError and "outputSchema" in known:
                    validate(response.structuredContent, known["outputSchema"], registry=Registry())
        except Exception as error:
            if isinstance(error, McpError) and error.error.code not in (
                HTTPStatus.REQUEST_TIMEOUT, CONNECTION_CLOSED,
            ):
                return {"error": "mcp_error", "code": error.error.code, "message": error.error.message}
            # A lost response cannot prove that a remote mutation did not happen.
            return {
                "error": "execution_outcome_unknown",
                "message": "The MCP tool may have executed, but its result could not be obtained.",
                "server": server,
                "tool": tool,
            }
        result = response.model_dump(mode="json", exclude_none=True)
        for block in result.get("content", []):
            if block["type"] in ("image", "audio"):
                block.pop("data", None)
                block["unsupported"] = True
            elif block["type"] == "resource" and "blob" in block["resource"]:
                block["resource"].pop("blob")
                block["unsupported"] = True
        return result

    def remember_loaded(self, key: SessionKey, result: dict[str, Any]) -> None:
        """Commit complete definitions only after their tool-result event has been saved."""
        definitions = {}
        for tool in result["tools"]:
            if "inputSchema" not in tool:
                raise ValueError("MCP tool definitions must include inputSchema")
            definitions[(result["server"], tool["name"])] = deepcopy(tool)
        self._loaded.setdefault(key, {}).update(definitions)

    async def aclose(self) -> None:
        self._closed = True
        connections = list(self._connections.values())
        self._connections.clear()
        self._loaded.clear()
        self._catalogs.clear()
        results = await asyncio.gather(*(connection.aclose() for connection in connections), return_exceptions=True)
        errors = [result for result in results if isinstance(result, BaseException)]
        if errors:
            raise BaseExceptionGroup("Failed to close MCP connections", errors)
