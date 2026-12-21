import json
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from lgagent import Agent, AgentEvent, MCPTools, RunContext, Runner, RunnerConfig, Tool, ToolContent
from lgagent.__main__ import add_numbers
from test_runner import completed, model_reply


class ToolTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = RunnerConfig(llm={"model": "test/model"})

    async def test_plain_functions_and_tool_objects_are_registered_and_executed_together(self):
        observed = []

        async def invoke(context: RunContext, arguments: dict):
            number = arguments.pop("number")
            return {"number": number, "session": list(context["session_key"])}

        async def after_publish(context: RunContext, event: AgentEvent):
            history = await runner.session_service.get_events("main", user_id="alice")
            self.assertEqual(history[-1], event)
            self.assertIs(context["cancelled"], runner._active[("alice", "main")]["cancelled"])
            observed.append(event.model_copy(deep=True))
            event.content.arguments["number"] = -1
            event.content.result["number"] = -1

        tool = Tool(
            schema={"type": "function", "function": {
                "name": "session_number", "description": "Return a number with its session.",
                "parameters": {"type": "object", "properties": {"number": {"type": "integer"}},
                               "required": ["number"]},
            }},
            invoke=invoke, after_publish=after_publish,
        )
        agent = Agent(name="assistant", tools=[add_numbers, tool])
        runner = Runner(agent, self.config)
        self.addAsyncCleanup(runner.aclose)
        with patch("litellm.acompletion", side_effect=[
            model_reply(calls=[
                ("plain", "add_numbers", '{"a":2,"b":3}'),
                ("custom", "session_number", '{"number":7}'),
            ]), model_reply(text="done"),
        ]) as model:
            events = await completed(runner.run("main", "Run", user_id="alice"))

        self.assertEqual(list(runner._tools), ["add_numbers", "session_number"])
        self.assertEqual(events[1].content.result, 5)
        self.assertEqual(events[2].content.arguments, {"number": 7})
        self.assertEqual(events[2].content.result, {"number": 7, "session": ["alice", "main"]})
        self.assertEqual(observed, [events[2]])
        self.assertIsNotNone(observed[0].round_id)
        history = await runner.session_service.get_events("main", user_id="alice")
        self.assertEqual(history[3], events[2])
        for request in model.call_args_list:
            self.assertEqual(request.kwargs["tools"], runner.tool_schemas)

    async def test_plain_function_rejects_invalid_arguments_before_execution(self):
        executed = []

        def remember(number: int) -> int:
            """Record a number."""
            executed.append(number)
            return number

        runner = Runner(Agent(name="assistant", tools=[remember]), self.config)
        self.addAsyncCleanup(runner.aclose)
        with patch("litellm.acompletion", side_effect=[
            model_reply(calls=[("invalid", "remember", '{"number":"3"}')]),
            model_reply(calls=[("retry", "remember", '{"number":3}')]),
            model_reply(text="done"),
        ]) as model:
            events = await completed(runner.run("main", "Run"))

        self.assertEqual(executed, [3])
        self.assertEqual(events[3].content.result, 3)
        error = json.loads(model.call_args_list[1].kwargs["messages"][-1]["content"])["error"]
        self.assertIn("number", error)
        self.assertIn("valid integer", error)

    async def test_sync_callback_can_bind_extra_user_parameters(self):
        from functools import partial

        observed = []

        def after_publish(label, context, event):
            observed.append((label, context["session_key"], event.content))

        tool = Tool.from_function(add_numbers, after_publish=partial(after_publish, "audit"))
        runner = Runner(Agent(name="assistant", tools=[tool]), self.config)
        self.addAsyncCleanup(runner.aclose)
        with patch("litellm.acompletion", side_effect=[
            model_reply(calls=[("sum", "add_numbers", '{"a":3,"b":4}')]),
            model_reply(text="done"),
        ]):
            events = await completed(runner.run("main", "Run", user_id="alice"))
        self.assertEqual(observed, [("audit", ("alice", "main"), events[1].content)])

    async def test_callbacks_observe_saved_errors_and_cancelled_calls(self):
        executed = []
        observed = []

        def fail(number: int):
            """Raise an error while recording which calls ran."""
            executed.append(number)
            raise ValueError("tool failed")

        def after_publish(context, event):
            observed.append(event)
            context["cancelled"].set()

        runner = Runner(Agent(name="assistant", tools=[
            Tool.from_function(fail, after_publish=after_publish),
        ]), self.config)
        self.addAsyncCleanup(runner.aclose)
        with patch("litellm.acompletion", return_value=model_reply(calls=[
            ("failed", "fail", '{"number":1}'), ("skipped", "fail", '{"number":2}'),
        ])):
            events = await completed(runner.run("main", "Run"))
        self.assertEqual(executed, [1])
        self.assertEqual(observed, events[1:])
        self.assertEqual(observed[0].content.result, {"error": "ValueError: tool failed"})
        self.assertEqual(observed[1].content.result, {"error": "cancelled"})
        self.assertEqual(await runner.session_service.get_round_status("main"), "cancelled")

    async def test_unsaved_results_do_not_trigger_callbacks_or_replay_tools(self):
        executed = []
        observed = []

        def remember(number: int) -> int:
            """Record a number."""
            executed.append(number)
            return number

        runner = Runner(Agent(name="assistant", tools=[
            Tool.from_function(remember, after_publish=lambda context, event: observed.append(event)),
        ]), self.config)
        self.addAsyncCleanup(runner.aclose)
        append = runner.session_service.append_events

        async def save(session_id, events, **kwargs):
            if any(isinstance(event.content, ToolContent) for event in events):
                raise RuntimeError("save failed")
            return await append(session_id, events, **kwargs)

        with (
            patch.object(runner.session_service, "append_events", side_effect=save),
            patch("litellm.acompletion", return_value=model_reply(calls=[
                ("remember", "remember", '{"number":1}'),
            ])),
        ):
            with self.assertRaisesRegex(RuntimeError, "save failed"):
                await completed(runner.run("main", "Run"))
        with patch("litellm.acompletion", return_value=model_reply(text="Outcome unknown")):
            await completed(runner.run("main"))
        self.assertEqual(executed, [1])
        self.assertEqual(observed, [])

    async def test_callback_failure_preserves_saved_result_without_replaying(self):
        executed = []
        callbacks = []

        def remember(number: int) -> int:
            """Record a number."""
            executed.append(number)
            return number

        async def after_publish(context, event):
            callbacks.append(event)
            raise RuntimeError("callback failed")

        runner = Runner(Agent(name="assistant", tools=[
            Tool.from_function(remember, after_publish=after_publish),
        ]), self.config)
        self.addAsyncCleanup(runner.aclose)
        with patch("litellm.acompletion", return_value=model_reply(calls=[
            ("remember", "remember", '{"number":1}'),
        ])):
            with self.assertRaisesRegex(RuntimeError, "callback failed"):
                await completed(runner.run("main", "Run"))
        self.assertEqual(await runner.session_service.get_round_status("main"), "failed")
        history = await runner.session_service.get_events("main")
        self.assertEqual(history[-1].content.result, 1)
        with patch("litellm.acompletion", return_value=model_reply(text="done")):
            await completed(runner.run("main"))
        self.assertEqual(executed, [1])
        self.assertEqual(len(callbacks), 1)

    async def test_results_are_json_values_and_unsupported_returns_become_errors(self):
        circular = []
        circular.append(circular)
        valid = [None, True, 7, 1.5, "plain text", [1, "two"], {"ok": True}]
        invalid = [object(), {1, 2}, b"bytes", float("nan"), float("inf"), circular]
        values = valid + invalid

        def result(index: int):
            """Return the selected test value."""
            return values[index]

        runner = Runner(Agent(name="assistant", tools=[result]), self.config)
        self.addAsyncCleanup(runner.aclose)
        with patch("litellm.acompletion", side_effect=[
            model_reply(calls=[(str(index), "result", json.dumps({"index": index}))
                               for index in range(len(values))]),
            model_reply(text="done"),
        ]):
            events = await completed(runner.run("main", "Run"))
        results = [event.content.result for event in events if isinstance(event.content, ToolContent)]
        self.assertEqual(results[:len(valid)], valid)
        self.assertTrue(all("error" in result for result in results[len(valid):]))
        history = await runner.session_service.get_events("main")
        json.dumps([event.model_dump(mode="json") for event in history], allow_nan=False)

    def test_tool_objects_share_name_conflict_checks_with_plain_and_mcp_tools(self):
        tool = Tool.from_function(add_numbers)
        with self.assertRaisesRegex(ValueError, "Duplicate tool name"):
            Agent(name="assistant", tools=[add_numbers, tool])
        server = MCPTools(name="docs", description="Docs", url="https://mcp.example/mcp")
        schema = {"type": "function", "function": {"name": "load_mcp_tools"}}
        with self.assertRaisesRegex(ValueError, "Reserved MCP tool name"):
            Agent(name="assistant", tools=[Tool(schema, tool.invoke), server])

    def test_tool_construction_validates_definitions_and_copies_input_schema(self):
        tool = Tool.from_function(add_numbers)
        schema = {"type": "function", "function": {"name": "custom"}}
        custom = Tool(schema, tool.invoke)
        schema["function"]["name"] = "changed"
        self.assertEqual(custom.name, "custom")
        for invalid in (None, {}, {"type": "function", "function": {"name": "bad name"}}):
            with self.subTest(schema=invalid), self.assertRaises(ValueError):
                Tool(invalid, tool.invoke)
        with self.assertRaisesRegex(TypeError, "invoke must be callable"):
            Tool(custom.schema, None)
        with self.assertRaisesRegex(TypeError, "after_publish must be callable"):
            Tool(custom.schema, tool.invoke, after_publish=1)
        with self.assertRaisesRegex(TypeError, "synchronous Python functions"):
            Tool.from_function(tool.invoke)

        def positional(number, /):
            return number

        with self.assertRaisesRegex(TypeError, "keyword arguments"):
            Tool.from_function(positional)
