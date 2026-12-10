import asyncio
from copy import deepcopy
from importlib.util import find_spec
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from unittest import IsolatedAsyncioTestCase, SkipTest
from unittest.mock import AsyncMock, patch

if find_spec("mcp") is None:
    raise SkipTest("Install lgagent[mcp] to run MCP tests")

import httpx
from jsonschema import ValidationError
from mcp.server.fastmcp import FastMCP
from mcp.shared.exceptions import McpError
from mcp.types import CallToolResult, ErrorData, ListToolsResult, TextContent, Tool

from lgagent import Agent, InMemorySessionService, MCPTools, Runner, RunnerConfig, ToolContent
from lgagent.tool.mcp import MCPManager
from test_runner import completed, model_reply


class FakeSession:
    def __init__(self):
        self.tools = [Tool(
            name="echo", description="REMOTE_DETAIL_SENTINEL: Echo text",
            inputSchema={
                "description": "INPUT_SCHEMA_SENTINEL",
                "type": "object", "properties": {"value": {"type": "string"}},
                "required": ["value"], "additionalProperties": False,
            },
            outputSchema={
                "description": "OUTPUT_SCHEMA_SENTINEL",
                "type": "object", "properties": {
                    "value": {"type": "string"}, "calls": {"type": "integer"},
                },
                "required": ["value", "calls"], "additionalProperties": False,
            },
        )]
        self.list_calls = []
        self.call_calls = []
        self.error = None

    async def list_tools(self, cursor=None):
        self.list_calls.append(cursor)
        await asyncio.sleep(0)
        offset = int(cursor or 0)
        end = offset + 25
        return ListToolsResult(
            tools=self.tools[offset:end],
            nextCursor=str(end) if end < len(self.tools) else None,
        )

    async def call_tool(self, name, arguments):
        self.call_calls.append((name, deepcopy(arguments)))
        if self.error:
            raise self.error
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(arguments))],
            structuredContent={"calls": len(self.call_calls), **arguments},
        )

    async def send_request(self, request, result_type):
        params = request.root.params
        return await self.call_tool(params.name, params.arguments)


class MCPTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.server = MCPTools(name="docs", description="Document tools", url="https://mcp.example/mcp")
        self.manager = MCPManager([self.server])
        self.fake = FakeSession()
        self.session_patch = patch.object(self.manager, "_session", AsyncMock(return_value=self.fake))
        self.session_patch.start()
        self.key = ("alice", "main")

    async def asyncTearDown(self):
        self.session_patch.stop()
        await self.manager.aclose()

    def test_configuration_and_fixed_tool_registration(self):
        agent = Agent(name="assistant", tools=[self.server, self.server.model_copy(update={"name": "other"})])
        self.assertEqual([item["function"]["name"] for item in agent.tool_schemas],
                         ["discover_mcp_tools", "load_mcp_tools", "call_mcp_tool"])
        self.assertEqual(list(agent.mcp_tools), ["docs", "other"])
        self.assertNotIn("REMOTE_DETAIL_SENTINEL", json.dumps(agent.tool_schemas))
        with self.assertRaisesRegex(ValueError, "Duplicate MCP server"):
            Agent(name="assistant", tools=[self.server, self.server])

        def discover_mcp_tools():
            return None

        def load_mcp_tools():
            return None

        def call_mcp_tool():
            return None

        for tool in (discover_mcp_tools, load_mcp_tools, call_mcp_tool):
            with self.subTest(tool=tool.__name__), self.assertRaisesRegex(ValueError, "Reserved MCP tool"):
                Agent(name="assistant", tools=[tool, self.server])
        for options in ({"transport": "stdio"}, {"command": "python"}, {"url": "file://bad"}):
            with self.subTest(options=options), self.assertRaises(ValueError):
                MCPTools(name="invalid", description="Invalid", **options)

    async def test_pagination_limit_search_and_concurrent_cache_reuse(self):
        self.fake.tools.extend(Tool(
            name=f"tool_{index:02}", description="Document lookup", inputSchema={"type": "object"},
        ) for index in range(40))
        results = await asyncio.gather(*(
            self.manager.execute(self.key, "discover_mcp_tools", {"server": "docs"}) for _ in range(3)
        ))
        self.assertEqual(self.fake.list_calls, [None, "25"])
        self.assertTrue(all(len(result["tools"]) == 20 and result["has_more"] for result in results))
        self.assertTrue(all(set(tool) == {"name", "description"} for result in results for tool in result["tools"]))
        self.assertNotIn(self.key, self.manager._loaded)
        first = results[0]
        self.assertEqual(first["next_offset"], 20)
        second = await self.manager.execute(self.key, "discover_mcp_tools", {
            "server": "docs", "limit": 100, "offset": first["next_offset"],
        })
        self.assertEqual(len(second["tools"]), 20)
        self.assertTrue(second["has_more"])
        self.assertEqual(second["next_offset"], 40)
        last = await self.manager.execute(self.key, "discover_mcp_tools", {
            "server": "docs", "offset": second["next_offset"],
        })
        self.assertEqual([tool["name"] for tool in last["tools"]], ["tool_39"])
        self.assertFalse(last["has_more"])
        self.assertIsNone(last["next_offset"])
        names = [tool["name"] for page in (first, second, last) for tool in page["tools"]]
        self.assertEqual(names, ["echo", *(f"tool_{index:02}" for index in range(40))])
        for offset in (41, 100):
            empty = await self.manager.execute(self.key, "discover_mcp_tools", {
                "server": "docs", "offset": offset,
            })
            self.assertEqual(empty["tools"], [])
            self.assertFalse(empty["has_more"])
            self.assertIsNone(empty["next_offset"])
        for offset in (-1, "20", 1.5, True, None):
            with self.subTest(offset=offset), self.assertRaises(ValidationError):
                await self.manager.execute(self.key, "discover_mcp_tools", {"server": "docs", "offset": offset})
        filtered = await self.manager.execute(self.key, "discover_mcp_tools", {
            "server": "docs", "query": "lookup", "offset": 20,
        })
        self.assertEqual([tool["name"] for tool in filtered["tools"]],
                         [f"tool_{index:02}" for index in range(20, 40)])
        self.assertFalse(filtered["has_more"])
        self.assertIsNone(filtered["next_offset"])
        selected = await self.manager.execute(self.key, "discover_mcp_tools", {
            "server": "docs", "query": "echo", "limit": 100,
        })
        self.assertEqual([tool["name"] for tool in selected["tools"]], ["echo"])
        self.assertEqual(len(self.fake.list_calls), 2)
        selected["tools"][0]["description"] = "Changed outside manager"
        again = await self.manager.execute(self.key, "discover_mcp_tools", {"server": "docs", "query": "echo"})
        self.assertIn("REMOTE_DETAIL_SENTINEL", again["tools"][0]["description"])
        named = await self.manager.execute(self.key, "discover_mcp_tools", {
            "server": "docs", "query": "tool_39",
        })
        self.assertEqual([tool["name"] for tool in named["tools"]], ["tool_39"])
        missing = await self.manager.execute(self.key, "discover_mcp_tools", {
            "server": "docs", "query": "unavailable_xyz",
        })
        self.assertEqual(missing["tools"], [])
        self.assertFalse(missing["has_more"])
        self.assertIsNone(missing["next_offset"])
        self.assertEqual(self.fake.list_calls, [None, "25"])

    async def test_summaries_omit_schemas_and_default_missing_descriptions(self):
        self.fake.tools.append(Tool(name="unnamed_description", inputSchema={"type": "object"}))
        result = await self.manager.execute(self.key, "discover_mcp_tools", {"server": "docs"})
        self.assertEqual(result["tools"], [
            {"name": "echo", "description": self.fake.tools[0].description},
            {"name": "unnamed_description", "description": ""},
        ])
        self.assertNotIn("INPUT_SCHEMA_SENTINEL", json.dumps(result))
        self.assertNotIn("OUTPUT_SCHEMA_SENTINEL", json.dumps(result))

    async def test_loading_returns_all_selected_definitions_without_pagination(self):
        self.fake.tools.extend(Tool(
            name=f"tool_{index:02}", inputSchema={"type": "object"},
        ) for index in range(25))
        await self.manager.execute(self.key, "discover_mcp_tools", {"server": "docs"})
        names = [*(f"tool_{index:02}" for index in reversed(range(25))), "echo"]
        result = await self.manager.execute(self.key, "load_mcp_tools", {
            "server": "docs", "tools": [names[0], *names, names[-1]],
        })
        self.assertEqual(set(result), {"server", "tools"})
        self.assertEqual([tool["name"] for tool in result["tools"]], names)
        self.assertGreater(len(result["tools"]), self.server.discovery_limit)
        self.assertEqual(result["tools"][-1]["inputSchema"], self.fake.tools[0].inputSchema)
        self.assertEqual(result["tools"][-1]["outputSchema"], self.fake.tools[0].outputSchema)
        self.assertNotIn(self.key, self.manager._loaded)
        result["tools"][-1]["inputSchema"]["properties"]["value"]["type"] = "integer"
        again = await self.manager.execute(self.key, "load_mcp_tools", {"server": "docs", "tools": ["echo"]})
        self.assertEqual(again["tools"][0]["inputSchema"]["properties"]["value"]["type"], "string")
        self.manager.remember_loaded(self.key, again)
        repeated = await self.manager.execute(self.key, "load_mcp_tools", {"server": "docs", "tools": ["echo"]})
        self.assertEqual(repeated, again)
        self.assertEqual(self.fake.list_calls, [None, "25"])
        self.assertEqual(self.fake.call_calls, [])

    async def test_loading_validates_names_and_rejects_pagination(self):
        for tools in (None, [], "echo", {}, [""], [1], [True], [{}]):
            with self.subTest(tools=tools), self.assertRaises(ValidationError):
                await self.manager.execute(self.key, "load_mcp_tools", {"server": "docs", "tools": tools})
        with self.assertRaises(ValidationError):
            await self.manager.execute(self.key, "load_mcp_tools", {"server": "docs"})
        for options in ({"limit": 1}, {"offset": 0}, {"query": "echo"}):
            with self.subTest(options=options), self.assertRaises(ValidationError):
                await self.manager.execute(self.key, "load_mcp_tools", {
                    "server": "docs", "tools": ["echo"], **options,
                })
        with self.assertRaisesRegex(ValueError, "Unknown MCP server"):
            await self.manager.execute(self.key, "load_mcp_tools", {"server": "unknown", "tools": ["echo"]})
        self.assertEqual(self.fake.list_calls, [])

    async def test_missing_tool_fails_the_entire_load(self):
        result = await self.manager.execute(self.key, "load_mcp_tools", {
            "server": "docs", "tools": ["echo", "absent", "echo", "missing", "absent"],
        })
        self.assertEqual(result["error"], "tool_not_found")
        self.assertEqual(result["server"], "docs")
        self.assertEqual(result["missing_tools"], ["absent", "missing"])
        self.assertNotIn("tools", result)
        self.assertNotIn(self.key, self.manager._loaded)
        call = {"server": "docs", "tool": "echo", "arguments": {"value": "one"}}
        self.assertEqual((await self.manager.execute(self.key, "call_mcp_tool", call))["error"], "tool_not_loaded")
        self.assertEqual(self.fake.call_calls, [])

    async def test_loading_is_committed_per_conversation_and_arguments_are_validated(self):
        summaries = await self.manager.execute(self.key, "discover_mcp_tools", {"server": "docs"})
        call = {"server": "docs", "tool": "echo", "arguments": {"value": "one"}}
        self.assertEqual((await self.manager.execute(self.key, "call_mcp_tool", call))["error"],
                         "tool_not_loaded")
        with self.assertRaisesRegex(ValueError, "inputSchema"):
            self.manager.remember_loaded(self.key, summaries)
        self.assertNotIn(self.key, self.manager._loaded)
        result = await self.manager.execute(self.key, "load_mcp_tools", {"server": "docs", "tools": ["echo"]})
        self.assertEqual((await self.manager.execute(self.key, "call_mcp_tool", call))["error"], "tool_not_loaded")
        self.manager.remember_loaded(self.key, result)
        result["tools"][0]["inputSchema"]["properties"]["value"]["type"] = "integer"
        self.assertEqual((await self.manager.execute(self.key, "call_mcp_tool", call))["structuredContent"]["value"], "one")
        for key in (("bob", "main"), ("alice", "other")):
            self.assertEqual((await self.manager.execute(key, "call_mcp_tool", call))["error"], "tool_not_loaded")
        with self.assertRaises(ValidationError):
            await self.manager.execute(self.key, "call_mcp_tool", {**call, "arguments": {"value": 1}})
        self.assertEqual(len(self.fake.call_calls), 1)

    async def test_expired_catalog_and_changed_definitions_require_reloading(self):
        result = await self.manager.execute(self.key, "load_mcp_tools", {"server": "docs", "tools": ["echo"]})
        self.manager.remember_loaded(self.key, result)
        self.fake.tools[0] = self.fake.tools[0].model_copy(update={"description": "New definition"})
        with patch("lgagent.tool.mcp.monotonic", return_value=monotonic() + 301):
            result = await self.manager.execute(self.key, "call_mcp_tool", {
                "server": "docs", "tool": "echo", "arguments": {"value": "one"},
            })
        self.assertEqual(result["error"], "tool_definition_changed")
        self.assertNotIn(("docs", "echo"), self.manager._loaded[self.key])
        self.assertEqual(self.fake.list_calls, [None, None])
        self.assertEqual(self.fake.call_calls, [])

    async def test_catalog_invalidation_allows_reloading_changed_details(self):
        result = await self.manager.execute(self.key, "load_mcp_tools", {"server": "docs", "tools": ["echo"]})
        self.manager.remember_loaded(self.key, result)
        schema = {**self.fake.tools[0].inputSchema, "description": "Updated schema"}
        self.fake.tools[0] = self.fake.tools[0].model_copy(update={"inputSchema": schema})
        self.manager._invalidate("docs")
        call = {"server": "docs", "tool": "echo", "arguments": {"value": "one"}}
        self.assertEqual((await self.manager.execute(self.key, "call_mcp_tool", call))["error"],
                         "tool_definition_changed")
        self.assertEqual((await self.manager.execute(self.key, "call_mcp_tool", call))["error"], "tool_not_loaded")
        result = await self.manager.execute(self.key, "load_mcp_tools", {"server": "docs", "tools": ["echo"]})
        self.assertEqual(result["tools"][0]["inputSchema"], schema)
        self.manager.remember_loaded(self.key, result)
        self.assertEqual((await self.manager.execute(self.key, "call_mcp_tool", call))["structuredContent"]["value"], "one")
        self.assertEqual(self.fake.list_calls, [None, None])
        self.assertEqual(len(self.fake.call_calls), 1)

    async def test_remote_failures_do_not_replay_calls(self):
        result = await self.manager.execute(self.key, "load_mcp_tools", {"server": "docs", "tools": ["echo"]})
        self.manager.remember_loaded(self.key, result)
        self.fake.error = TimeoutError("lost response")
        call = {"server": "docs", "tool": "echo", "arguments": {"value": "one"}}
        result = await self.manager.execute(self.key, "call_mcp_tool", call)
        self.assertEqual(result["error"], "execution_outcome_unknown")
        self.assertEqual(len(self.fake.call_calls), 1)
        self.fake.error = McpError(ErrorData(code=-32602, message="Invalid arguments"))
        result = await self.manager.execute(self.key, "call_mcp_tool", call)
        self.assertEqual(result["error"], "mcp_error")
        self.assertEqual(len(self.fake.call_calls), 2)
        self.fake.error = McpError(ErrorData(code=-32000, message="Connection closed"))
        result = await self.manager.execute(self.key, "call_mcp_tool", call)
        self.assertEqual(result["error"], "execution_outcome_unknown")
        self.assertEqual(len(self.fake.call_calls), 3)

    async def test_summaries_and_failed_loads_do_not_enable_calls(self):
        service = InMemorySessionService()
        self.addAsyncCleanup(service.aclose)
        runner = Runner(Agent(name="assistant", tools=[self.server]),
                        RunnerConfig(llm={"model": "test/model"}), session_service=service)
        with (
            patch.object(runner.mcp, "_session", AsyncMock(return_value=self.fake)),
            patch("litellm.acompletion", side_effect=[
                model_reply(calls=[("find", "discover_mcp_tools", '{"server":"docs"}')]),
                model_reply(calls=[("first", "call_mcp_tool", '{"server":"docs","tool":"echo","arguments":{"value":"one"}}')]),
                model_reply(calls=[("load", "load_mcp_tools", '{"server":"docs","tools":["echo","absent"]}')]),
                model_reply(calls=[("second", "call_mcp_tool", '{"server":"docs","tool":"echo","arguments":{"value":"two"}}')]),
                model_reply(text="Tool details are required."),
            ]),
        ):
            async with runner:
                events = await completed(runner.run("main", "Find tools", user_id="alice"))
                self.assertNotIn(self.key, runner.mcp._loaded)
        errors = [event.content.result["error"] for event in events
                  if isinstance(event.content, ToolContent) and "error" in event.content.result]
        self.assertEqual(errors, ["tool_not_loaded", "tool_not_found", "tool_not_loaded"])
        self.assertEqual(self.fake.call_calls, [])

    async def test_failed_detail_save_does_not_change_loaded_state(self):
        service = InMemorySessionService()
        runner = Runner(Agent(name="assistant", tools=[self.server]),
                        RunnerConfig(llm={"model": "test/model"}), session_service=service)
        append = service.append_events

        async def save(session_id, events, **kwargs):
            if any(isinstance(event.content, ToolContent) for event in events):
                raise RuntimeError("Could not save tool details")
            await append(session_id, events, **kwargs)

        with (
            patch.object(runner.mcp, "_session", AsyncMock(return_value=self.fake)),
            patch.object(service, "append_events", side_effect=save),
            patch("litellm.acompletion", return_value=model_reply(
                calls=[("load", "load_mcp_tools", '{"server":"docs","tools":["echo"]}')],
            )),
        ):
            async with runner:
                with self.assertRaisesRegex(RuntimeError, "Could not save tool details"):
                    await completed(runner.run("main", "Find tools", user_id="alice"))
                self.assertNotIn(self.key, runner.mcp._loaded)
                self.assertEqual(self.fake.call_calls, [])
        await service.aclose()

    async def test_mixed_tools_share_dispatch_and_commit_mcp_details_after_save(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)

        def local_details() -> dict:
            """Return local data with a shape similar to an MCP load result."""
            return {"server": "local", "tools": []}

        runner = Runner(
            Agent(name="assistant", tools=[local_details, self.server]),
            RunnerConfig(llm={"model": "test/model"}, sandbox={"allow_host_execution": True}),
            workspace=directory.name,
        )
        self.addAsyncCleanup(runner.aclose)
        append = runner.session_service.append_events
        loaded_during_save = []

        async def save(session_id, events, **kwargs):
            loading = any(
                isinstance(event.content, ToolContent) and event.content.name == "load_mcp_tools"
                for event in events
            )
            if loading:
                loaded_during_save.append(self.key in runner.mcp._loaded)
            await append(session_id, events, **kwargs)
            if loading:
                loaded_during_save.append(self.key in runner.mcp._loaded)

        calls = [
            ("local", "local_details", "{}"),
            ("find", "discover_mcp_tools", '{"server":"docs"}'),
            ("load", "load_mcp_tools", '{"server":"docs","tools":["echo"]}'),
            ("write", "write_file", json.dumps({
                "path": "run.sh", "content": "printf 'SCRIPT_OUTPUT\\n'\n",
            })),
            ("script", "bash", '{"command":"bash run.sh","inputs":["run.sh"]}'),
            ("remote", "call_mcp_tool", '{"server":"docs","tool":"echo","arguments":{"value":"one"}}'),
        ]
        with (
            patch.object(runner.mcp, "_session", AsyncMock(return_value=self.fake)),
            patch.object(runner.session_service, "append_events", side_effect=save),
            patch("litellm.acompletion", side_effect=[
                model_reply(calls=calls), model_reply(text="done"),
                model_reply(calls=[calls[-1]]), model_reply(text="Load details first"),
            ]) as model,
        ):
            events = await completed(runner.run("main", "Use all tools", user_id="alice"))
            other = await completed(runner.run("main", "Call remote", user_id="bob"))

        results = [event.content for event in events if isinstance(event.content, ToolContent)]
        self.assertEqual([result.tool_call_id for result in results], [call[0] for call in calls])
        self.assertEqual(results[0].result, {"server": "local", "tools": []})
        self.assertEqual(results[4].result["stdout"].strip(), "SCRIPT_OUTPUT")
        self.assertEqual(results[5].result["structuredContent"]["value"], "one")
        self.assertEqual(loaded_during_save, [False, False])
        self.assertEqual(set(runner.mcp._loaded), {self.key})
        self.assertEqual(self.fake.call_calls, [("echo", {"value": "one"})])
        self.assertEqual(other[1].content.result["error"], "tool_not_loaded")
        for request in model.call_args_list:
            self.assertEqual(request.kwargs["tools"], runner.tool_schemas)

    async def test_shutdown_waits_for_started_mcp_call_and_saves_its_result(self):
        service = InMemorySessionService()
        runner = Runner(Agent(name="assistant", tools=[self.server]),
                        RunnerConfig(llm={"model": "test/model"}), session_service=service)
        runner.mcp.remember_loaded(self.key, {
            "server": "docs", "tools": [self.fake.tools[0].model_dump(exclude_none=True)],
        })
        started = asyncio.Event()
        release = asyncio.Event()
        call = self.fake.call_tool

        async def blocked(*args):
            started.set()
            await release.wait()
            return await call(*args)

        with (
            patch.object(runner.mcp, "_session", AsyncMock(return_value=self.fake)),
            patch.object(self.fake, "call_tool", side_effect=blocked),
            patch("litellm.acompletion", return_value=model_reply(calls=[(
                "echo", "call_mcp_tool", '{"server":"docs","tool":"echo","arguments":{"value":"one"}}',
            )])) as model,
        ):
            task = asyncio.create_task(completed(runner.run("main", "Echo", user_id="alice")))
            await asyncio.wait_for(started.wait(), 3)
            closing = asyncio.create_task(runner.aclose())
            await asyncio.sleep(0)
            self.assertFalse(closing.done())
            release.set()
            events = await asyncio.wait_for(task, 3)
            await asyncio.wait_for(closing, 3)
        self.assertEqual(events[-1].content.result["structuredContent"]["value"], "one")
        self.assertEqual(await service.get_round_status("main", user_id="alice"), "cancelled")
        model.assert_awaited_once()
        await service.aclose()

    async def test_two_rounds_keep_prompt_and_api_tools_identical(self):
        service = InMemorySessionService()
        runner = Runner(Agent(name="assistant", tools=[self.server]),
                        RunnerConfig(llm={"model": "test/model"}), session_service=service)
        self.fake.tools.append(Tool(
            name="unused", description="An unselected tool",
            inputSchema={"type": "object", "description": "UNSELECTED_SCHEMA_SENTINEL"},
        ))
        with (
            patch.object(runner.mcp, "_session", AsyncMock(return_value=self.fake)),
            patch("litellm.acompletion", side_effect=[
                model_reply(calls=[("find", "discover_mcp_tools", '{"server":"docs"}')]),
                model_reply(calls=[("load", "load_mcp_tools", '{"server":"docs","tools":["echo"]}')]),
                model_reply(calls=[("first", "call_mcp_tool", '{"server":"docs","tool":"echo","arguments":{"value":"one"}}')]),
                model_reply(text="One"),
                model_reply(calls=[("second", "call_mcp_tool", '{"server":"docs","tool":"echo","arguments":{"value":"two"}}')]),
                model_reply(text="Two"),
            ]) as model,
        ):
            async with runner:
                await completed(runner.run("main", "First", user_id="alice"))
                self.assertEqual(set(runner.mcp._loaded[self.key]), {("docs", "echo")})
                await completed(runner.run("main", "Second", user_id="alice"))
        requests = [call.kwargs for call in model.call_args_list]
        for request in requests:
            self.assertEqual(request["messages"][0], requests[0]["messages"][0])
            self.assertEqual(request["tools"], requests[0]["tools"])
            self.assertNotIn("REMOTE_DETAIL_SENTINEL", request["messages"][0]["content"])
            self.assertNotIn("INPUT_SCHEMA_SENTINEL", json.dumps(request["tools"]))
            self.assertNotIn("UNSELECTED_SCHEMA_SENTINEL", json.dumps(request["messages"]))
        self.assertIn("REMOTE_DETAIL_SENTINEL", requests[1]["messages"][-1]["content"])
        self.assertNotIn("INPUT_SCHEMA_SENTINEL", json.dumps(requests[1]["messages"]))
        self.assertNotIn("OUTPUT_SCHEMA_SENTINEL", json.dumps(requests[1]["messages"]))
        self.assertIn("INPUT_SCHEMA_SENTINEL", requests[2]["messages"][-1]["content"])
        self.assertIn("OUTPUT_SCHEMA_SENTINEL", requests[2]["messages"][-1]["content"])
        history = await service.get_events("main", user_id="alice")
        self.assertEqual(sum(isinstance(event.content, ToolContent) and event.content.name == "discover_mcp_tools"
                             for event in history), 1)
        self.assertEqual(sum(isinstance(event.content, ToolContent) and event.content.name == "load_mcp_tools"
                             for event in history), 1)
        self.assertEqual(len(self.fake.list_calls), 1)
        self.assertEqual(len(self.fake.call_calls), 2)
        with self.assertRaisesRegex(RuntimeError, "closed"):
            await completed(runner.run("main", "After close"))
        await service.aclose()

    async def test_stdio_connections_survive_rounds_and_are_isolated(self):
        server = MCPTools(
            name="stdio", description="Echo tools", transport="stdio", command=sys.executable,
            args=(str(Path(__file__).with_name("mcp_server.py")),),
        )
        manager = MCPManager([server, server.model_copy(update={"name": "other"})])
        self.addAsyncCleanup(manager.aclose)
        config = RunnerConfig(llm={"model": "test/model"})
        async with Runner(Agent(name="assistant", tools=[server]), config) as runner:
            for name in ("stdio", "other"):
                summaries = await manager.execute(self.key, "discover_mcp_tools", {"server": name})
                self.assertNotIn("inputSchema", summaries["tools"][0])
                result = await manager.execute(self.key, "load_mcp_tools", {"server": name, "tools": ["echo"]})
                manager.remember_loaded(self.key, result)
            call = {"server": "stdio", "tool": "echo", "arguments": {"value": "one"}}
            first = await manager.execute(self.key, "call_mcp_tool", call)
            second = await manager.execute(self.key, "call_mcp_tool", call)
            other = await manager.execute(self.key, "call_mcp_tool", {**call, "server": "other"})
            self.assertIn("structuredContent", first, first)
            self.assertEqual(first["structuredContent"]["calls"], 1)
            self.assertEqual(second["structuredContent"]["calls"], 2)
            self.assertEqual(first["structuredContent"]["pid"], second["structuredContent"]["pid"])
            self.assertNotEqual(first["structuredContent"]["pid"], other["structuredContent"]["pid"])
            bob = ("bob", "main")
            await manager.execute(bob, "discover_mcp_tools", {"server": "stdio"})
            self.assertEqual((await manager.execute(bob, "call_mcp_tool", call))["error"], "tool_not_loaded")
            result = await manager.execute(bob, "load_mcp_tools", {"server": "stdio", "tools": ["echo"]})
            manager.remember_loaded(bob, result)
            isolated = await manager.execute(bob, "call_mcp_tool", call)
            self.assertEqual(isolated["structuredContent"]["calls"], 1)
            self.assertNotEqual(first["structuredContent"]["pid"], isolated["structuredContent"]["pid"])

    async def test_streamable_http_uses_sdk_and_configured_headers(self):
        server = FastMCP("http", stateless_http=True, json_response=True, log_level="ERROR")

        @server.tool()
        def echo(value: str) -> str:
            """Echo text over HTTP."""
            return value

        app = server.streamable_http_app()
        client_class = httpx.AsyncClient
        clients = []

        def create_client(**kwargs):
            client = client_class(transport=httpx.ASGITransport(app=app), **kwargs)
            clients.append(client)
            return client

        manager = MCPManager([MCPTools(
            name="http", description="HTTP tools", url="http://localhost:8000/mcp",
            headers={"Authorization": "Bearer test-only"},
        )])
        async with server.session_manager.run():
            with patch("httpx.AsyncClient", side_effect=create_client):
                try:
                    summaries = await manager.execute(self.key, "discover_mcp_tools", {"server": "http"})
                    self.assertNotIn("inputSchema", summaries["tools"][0])
                    result = await manager.execute(self.key, "load_mcp_tools", {"server": "http", "tools": ["echo"]})
                    manager.remember_loaded(self.key, result)
                    result = await manager.execute(self.key, "call_mcp_tool", {
                        "server": "http", "tool": "echo", "arguments": {"value": "HTTP works"},
                    })
                    self.assertFalse(result["isError"])
                    self.assertEqual(result["content"][0]["text"], "HTTP works")
                    self.assertEqual(clients[0].headers["Authorization"], "Bearer test-only")
                finally:
                    await manager.aclose()
        self.assertTrue(all(client.is_closed for client in clients))
