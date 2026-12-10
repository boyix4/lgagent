import asyncio
import json
import signal
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from litellm import ModelResponseStream
from pydantic import ValidationError

from lgagent import (
    Agent,
    AgentEvent,
    AssistantContent,
    Runner,
    RunnerConfig,
    ToolCall,
    ToolContent,
    UserContent,
)
from lgagent.__main__ import _chat, add_numbers
from lgagent.utils.events import pending_tool_calls


def chunk(*, text=None, calls=(), think=None, finish=None):
    return ModelResponseStream(choices=[{
        "index": 0,
        "finish_reason": finish,
        "delta": {
            "content": text,
            "reasoning_content": think,
            "tool_calls": [
                {"index": index, "id": call_id, "type": "function",
                 "function": {"name": name, "arguments": args}}
                for index, call_id, name, args in calls
            ] or None,
        },
    }])


async def model_reply(*, text=None, calls=(), think=None):
    yield chunk(text=text, calls=[(i, *call) for i, call in enumerate(calls)], think=think)
    yield chunk(finish="tool_calls" if calls else "stop")


async def completed(stream):
    return [event async for event in stream if not event.partial]


class RunnerTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = RunnerConfig(llm={
            "model": "deepseek/deepseek-flash",
            "api_key": "test-key",
            "api_base": "https://api.deepseek.com",
            "completion_options": {"extra_body": {"thinking": {"type": "disabled"}}},
        })

    def test_agent_name_and_event_author_are_required_and_nonblank(self):
        with self.assertRaises(TypeError):
            Agent()
        with self.assertRaises(ValidationError):
            AgentEvent(role="user", content=UserContent(text="Hello"))
        for name in (None, "", " \t"):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    Agent(name=name)
                with self.assertRaises(ValidationError):
                    AgentEvent(author=name, role="user", content=UserContent(text="Hello"))
        self.assertEqual(Agent(name=" analyst ").name, "analyst")
        event = AgentEvent(author=" analyst ", role="user", content=UserContent(text="Hello"))
        self.assertEqual(event.author, "analyst")

    async def test_explicit_user_event_is_saved_with_user_author(self):
        runner = Runner(Agent(name="assistant"), self.config)
        message = AgentEvent(author="assistant", role="user", content=UserContent(text="Hello"))
        with patch("litellm.acompletion", return_value=model_reply(text="Hi")):
            await completed(runner.run("explicit-user", message))
        saved, reply = await runner.session_service.get_events("explicit-user")
        self.assertEqual((saved.role, saved.author, saved.content), ("user", "user", message.content))
        self.assertEqual(saved.round_id, reply.round_id)
        self.assertEqual(message.author, "assistant")

    def test_tool_results_are_paired_by_round_call_id_and_tool_name(self):
        call = ToolCall(tool_call_id="shared", name="add_numbers", arguments={"a": 2, "b": 3})
        history = [
            AgentEvent(author="first", role="assistant", content=AssistantContent(tool_call=(call,)),
                       round_id="current"),
            AgentEvent.from_tool_result(call, 5, round_id="other"),
            AgentEvent.from_tool_result(call.model_copy(update={"name": "different_tool"}), 5,
                                        round_id="current"),
        ]
        self.assertEqual(pending_tool_calls(history), (call,))
        history.append(AgentEvent.from_tool_result(call, 5, round_id="current"))
        self.assertEqual(pending_tool_calls(history), ())

    async def test_text_and_reasoning_are_preserved_across_tool_calls(self):
        runner = Runner(Agent(name="assistant", instruction="Use arithmetic tools.",
                              tools=[add_numbers]), self.config)
        with patch("litellm.acompletion", side_effect=[
            model_reply(text="What is the second number?", think="Need a second operand."),
            model_reply(
                text="I'll add both numbers.\n",
                calls=[("call_1", "add_numbers", '{"a":2,"b":3}')],
                think="Add the operands.",
            ),
            model_reply(text="The sum is **5**.\n", think="The sum is five."),
        ]) as completion:
            question, = await completed(runner.run("main", "Add 2 to a number"))
            self.assertEqual(question.content.text, "What is the second number?")
            self.assertEqual(question.content.think, "Need a second operand.")
            self.assertEqual(await completed(runner.run("main")), [])
            self.assertEqual(await completed(runner.run("other")), [])
            events = await completed(runner.run("main", "3"))

        self.assertEqual([event.role for event in events], ["assistant", "tool", "assistant"])
        self.assertEqual(events[1].content, ToolContent(
            tool_call_id="call_1", name="add_numbers", arguments={"a": 2, "b": 3}, result=5,
        ))
        self.assertEqual(events[0].content.text, "I'll add both numbers.\n")
        self.assertEqual(events[0].content.think, "Add the operands.")
        self.assertEqual(events[-1].content.think, "The sum is five.")
        self.assertEqual(events[-1].content.text, "The sum is **5**.\n")
        self.assertEqual([event.role for event in await runner.session_service.get_events("main")],
                         ["user", "assistant", "user", "assistant", "tool", "assistant"])
        first_request = completion.call_args_list[0].kwargs
        self.assertEqual(first_request["model"], "deepseek/deepseek-flash")
        self.assertEqual(first_request["api_base"], "https://api.deepseek.com")
        self.assertEqual(first_request["extra_body"], {"thinking": {"type": "disabled"}})
        self.assertNotIn("response_format", first_request)
        self.assertEqual(first_request["tools"][0]["function"]["name"], "add_numbers")
        messages = completion.call_args.kwargs["messages"]
        self.assertEqual(messages[2]["content"], "What is the second number?")
        self.assertEqual(messages[-2]["content"], "I'll add both numbers.\n")
        self.assertEqual(messages[-2]["tool_calls"][0]["id"], "call_1")
        self.assertEqual(messages[-1], {"role": "tool", "tool_call_id": "call_1", "content": "5"})

    async def test_identity_and_json_prompt_are_used_after_tool_calls(self):
        agent = Agent(
            name="calculator",
            description="Perform arithmetic using the registered tools.",
            instruction="用中文回答，并提供计算依据。",
            tools=[add_numbers],
        )
        config = RunnerConfig(llm={"model": "test/model", "json_mode": True})
        runner = Runner(agent, config)
        with patch("litellm.acompletion", side_effect=[
            model_reply(calls=[("sum", "add_numbers", '{"a":2,"b":3}')]),
            model_reply(text='{"answer":5}'),
        ]) as completion:
            streamed = [event async for event in runner.run("json", "Add 2 and 3")]
            events = [event for event in streamed if not event.partial]

        self.assertEqual(events[-1].content.text, '{"answer":5}')
        self.assertEqual([event.author for event in events], ["calculator", "add_numbers", "calculator"])
        self.assertTrue(all(event.author == "calculator" for event in streamed if event.partial))
        history = await runner.session_service.get_events("json")
        self.assertEqual([event.author for event in history],
                         ["user", "calculator", "add_numbers", "calculator"])
        for call in completion.call_args_list:
            self.assertEqual(call.kwargs["response_format"], {"type": "json_object"})
            messages = call.kwargs["messages"]
            self.assertEqual(sum(message["role"] == "system" for message in messages), 1)
            system = messages[0]
            self.assertEqual(system["role"], "system")
            prompt = system["content"]
            self.assertTrue(prompt.startswith(
                "## identity\nYour name is calculator.\n"
                "Your role is: Perform arithmetic using the registered tools.\n\n",
            ))
            self.assertLess(prompt.index("## tool_usage\n"), prompt.index("## recovery\n"))
            self.assertLess(prompt.index("## recovery\n"), prompt.index("## json_output\n"))
            self.assertTrue(prompt.endswith("\n\n## instruction\n" + agent.instruction))
            self.assertTrue(prompt.removesuffix(agent.instruction).isascii())

    async def test_followup_rebuilds_system_prompt_without_accumulating_it(self):
        agent = Agent(name="assistant", instruction=" \n ")
        runner = Runner(agent, self.config)
        analyst = Runner(Agent(
            name="analyst",
            description="Analyze the available data.",
            instruction="Explain your conclusions.",
        ), self.config, session_service=runner.session_service)
        with patch("litellm.acompletion", side_effect=[
            model_reply(text="First answer"), model_reply(text="Second answer"),
        ]) as completion:
            await completed(runner.run("followup", "First question"))
            await completed(analyst.run("followup", "Follow up"))

        first, second = [call.kwargs["messages"] for call in completion.call_args_list]
        self.assertTrue(first[0]["content"].startswith("## identity\nYour name is assistant.\n\n"))
        self.assertEqual(first[0]["content"], first[0]["content"].strip())
        self.assertNotIn("## instruction\n", first[0]["content"])
        self.assertTrue(second[0]["content"].startswith("## identity\nYour name is analyst.\n"))
        self.assertIn("Your role is: Analyze the available data.", second[0]["content"])
        self.assertTrue(second[0]["content"].endswith("\n\n## instruction\nExplain your conclusions."))
        for messages in (first, second):
            self.assertEqual(sum(message["role"] == "system" for message in messages), 1)
            self.assertNotIn("Respond to the user with a JSON object.", messages[0]["content"])
            self.assertNotIn("## json_output\n", messages[0]["content"])
            self.assertNotIn("## mcp_tools\n", messages[0]["content"])
        self.assertEqual(second[1:], [
            {"role": "user", "content": "First question"},
            {"role": "assistant", "content": "First answer"},
            {"role": "user", "content": "Follow up"},
        ])
        history = await runner.session_service.get_events("followup")
        self.assertEqual([event.author for event in history],
                         ["user", "assistant", "user", "analyst"])

    async def test_generic_configuration_routes_tool_calls(self):
        config = RunnerConfig(llm={
            "model": "gemini/gemini-flash-latest",
            "api_base": "https://example.test",
            "json_mode": False,
            "completion_options": {"temperature": 0.2},
        })
        runner = Runner(Agent(name="assistant", tools=[add_numbers]), config)
        with patch("litellm.acompletion", side_effect=[
            model_reply(calls=[("call_1", "add_numbers", '{"a":3,"b":4}')]),
            model_reply(text="7"),
        ]) as completion:
            events = await completed(runner.run("main", "Add 3 and 4"))

        self.assertIsNone(events[0].content.text)
        self.assertEqual(events[-1].content.text, "7")
        for call in completion.call_args_list:
            self.assertEqual(call.kwargs["model"], "gemini/gemini-flash-latest")
            self.assertEqual(call.kwargs["api_base"], "https://example.test")
            self.assertEqual(call.kwargs["temperature"], 0.2)
            self.assertIsNone(call.kwargs["api_key"])
            self.assertTrue(call.kwargs["stream"])
            self.assertNotIn("response_format", call.kwargs)
            self.assertNotIn("extra_body", call.kwargs)
        self.assertEqual(completion.call_args.kwargs["messages"][-1]["content"], "7")

    async def test_users_with_same_session_id_have_independent_history_and_retry(self):
        runner = Runner(Agent(name="assistant"), self.config)
        with patch("litellm.acompletion", side_effect=[
            RuntimeError("temporary failure"),
            model_reply(text="Bob's answer"),
            model_reply(text="Alice's answer"),
        ]) as completion:
            with self.assertRaisesRegex(RuntimeError, "temporary failure"):
                await completed(runner.run("shared", "Alice's question", user_id="alice"))
            self.assertEqual(await completed(runner.run("shared", user_id="bob")), [])
            await completed(runner.run("shared", "Bob's question", user_id="bob"))
            await completed(runner.run("shared", user_id="alice"))

        for request, user in zip(completion.call_args_list, ("Alice", "Bob", "Alice")):
            self.assertEqual(request.kwargs["messages"][1:], [
                {"role": "user", "content": f"{user}'s question"},
            ])
        for user in ("Alice", "Bob"):
            history = await runner.session_service.get_events("shared", user_id=user.lower())
            self.assertEqual([event.content.text for event in history],
                             [f"{user}'s question", f"{user}'s answer"])
        self.assertEqual(await runner.session_service.get_events("shared"), [])

    def test_legacy_provider_configuration_is_rejected(self):
        with self.assertRaises(ValidationError):
            RunnerConfig(
                llm={"provider": "openai"},
                openai={"model": "openai/gpt-4o-mini", "api_key": "test-key"},
            )

    async def test_missing_tool_result_is_not_replayed_on_retry(self):
        executed = []

        def remember(number: int) -> int:
            """Record a number and return it."""
            executed.append(number)
            return number

        runner = Runner(Agent(name="assistant", tools=[remember]), self.config)
        await runner.session_service.append_events("restore", [
            AgentEvent(author="assistant", role="user", content=UserContent(text="Remember 4")),
            AgentEvent(author="assistant", role="assistant", content=AssistantContent(tool_call=(
                ToolCall(tool_call_id="call_1", name="remember", arguments={"number": 4}),
            ))),
        ])
        with patch("litellm.acompletion", side_effect=[
            RuntimeError("temporary failure"),
            model_reply(text="Recorded"),
        ]) as completion:
            with self.assertRaisesRegex(RuntimeError, "temporary failure"):
                await completed(runner.run("restore"))
            self.assertEqual((await runner.session_service.get_events("restore"))[-1].role, "tool")
            answer, = await completed(runner.run("restore"))

        self.assertEqual(answer.content.text, "Recorded")
        self.assertEqual(executed, [])
        self.assertTrue(all(call.kwargs["messages"][-1]["role"] == "tool"
                            for call in completion.call_args_list))
        result = json.loads(completion.call_args.kwargs["messages"][-1]["content"])
        self.assertEqual(result["error"], "execution_outcome_unknown")

    async def test_recovery_preserves_real_results_and_accepts_normal_user_retry(self):
        executed = []

        def remember(number: int) -> int:
            """Record a number and return it."""
            executed.append(number)
            return number

        runner = Runner(Agent(name="assistant", tools=[remember]), self.config)
        first = ToolCall(tool_call_id="saved", name="remember", arguments={"number": 1})
        missing = ToolCall(tool_call_id="missing", name="remember", arguments={"number": 2})
        await runner.session_service.append_events("restore", [
            AgentEvent(author="previous", role="user", content=UserContent(text="Remember both"), round_id="old"),
            AgentEvent(author="previous", role="assistant", content=AssistantContent(tool_call=(first, missing)),
                       round_id="old"),
            AgentEvent(author="previous", role="tool", content=ToolContent(**first.model_dump(), result=1),
                       round_id="old"),
        ])
        with patch("litellm.acompletion", side_effect=[
            model_reply(text="The second outcome is unknown. Shall I try it again?"),
            model_reply(calls=[("new", "remember", '{"number":2}')]),
            model_reply(text="Recorded 2"),
        ]) as completion:
            await completed(runner.run("restore"))
            self.assertEqual(executed, [])
            events = await completed(runner.run("restore", "Yes, try the second again"))

        self.assertEqual(executed, [2])
        self.assertEqual([event.role for event in events], ["assistant", "tool", "assistant"])
        messages = completion.call_args_list[0].kwargs["messages"]
        self.assertEqual(json.loads(messages[-2]["content"]), 1)
        self.assertEqual(json.loads(messages[-1]["content"])["error"], "execution_outcome_unknown")
        self.assertIn("execution_outcome_unknown", messages[0]["content"])
        history = await runner.session_service.get_events("restore")
        tools = [event for event in history if event.role == "tool"]
        self.assertEqual([event.content.tool_call_id for event in tools], ["saved", "missing", "new"])
        self.assertEqual([event.author for event in tools], ["previous", "remember", "remember"])
        self.assertEqual(tools[1].round_id, "old")
        users = [event for event in history if event.role == "user"]
        self.assertEqual([event.author for event in users], ["previous", "user"])
        self.assertNotEqual(users[-1].round_id, "old")
        self.assertTrue(users[-1].round_id)

    async def test_partial_tool_arguments_are_never_executed_on_recovery(self):
        runner = Runner(Agent(name="assistant", tools=[add_numbers]), self.config)
        await runner.session_service.append_events("partial", [
            AgentEvent(author="assistant", role="user", content=UserContent(text="Add two numbers")),
            AgentEvent(author="assistant", role="assistant", partial=True, status="failed", content=AssistantContent(
                text="Starting", tool_call=(ToolCall(
                    tool_call_id="unfinished", name="add_numbers", arguments='{"a":',
                ),),
            )),
        ])
        with patch("litellm.acompletion", return_value=model_reply(text="Please repeat the numbers")) as llm:
            await completed(runner.run("partial"))
        self.assertEqual(llm.call_args.kwargs["messages"][-1], {
            "role": "assistant", "content": "Starting",
        })
        self.assertFalse(any(event.role == "tool"
                             for event in await runner.session_service.get_events("partial")))

    async def test_multiple_tool_results_include_failed_calls(self):
        runner = Runner(Agent(name="assistant", tools=[add_numbers]), self.config)
        with patch("litellm.acompletion", side_effect=[
            model_reply(calls=[
                ("valid", "add_numbers", '{"a":4,"b":2}'),
                ("invalid", "add_numbers", "[]"),
                ("missing", "other_tool", "{}"),
                ("unnamed", "", "{}"),
            ]),
            model_reply(text="6"),
        ]) as completion:
            events = await completed(runner.run("main", "Run tools"))

        self.assertEqual([event.content.tool_call_id for event in events[1:5]],
                         ["valid", "invalid", "missing", "unnamed"])
        self.assertEqual([event.author for event in events[1:5]],
                         ["add_numbers", "add_numbers", "other_tool", "<unknown tool>"])
        self.assertEqual(events[1].content.result, 6)
        self.assertIn("JSON object", events[2].content.result["error"])
        self.assertIn("Unknown tool", events[3].content.result["error"])
        self.assertIn("Unknown tool", events[4].content.result["error"])
        replayed_tools = completion.call_args.kwargs["messages"][-4:]
        self.assertEqual([message["tool_call_id"] for message in replayed_tools],
                         ["valid", "invalid", "missing", "unnamed"])

    async def test_live_fragments_and_interleaved_calls_are_saved_in_order(self):
        runner = Runner(Agent(name="assistant", tools=[add_numbers]), self.config)
        release = asyncio.Event()

        async def model():
            yield chunk(think="plan", text="Start", calls=[
                (0, "call_", "add_", '{"a":2,'), (1, "second", "add_numbers", "["),
            ])
            await release.wait()
            yield chunk(text=" here", calls=[
                (1, None, None, "]"), (0, "first", "numbers", '"b":3}'),
            ])
            yield chunk(finish="tool_calls")

        with patch("litellm.acompletion", side_effect=[model(), model_reply(text="Done")]):
            stream = runner.run("live", "Go")
            first = await asyncio.wait_for(anext(stream), timeout=3)
            self.assertIsInstance(first, AgentEvent)
            self.assertTrue(first.partial)
            self.assertEqual(first.content.think, "plan")
            self.assertEqual(first.content.text, "Start")
            self.assertEqual([e.role for e in await runner.session_service.get_events("live")], ["user"])
            release.set()
            events = [first]
            async for event in stream:
                events.append(event)
                if not event.partial:
                    self.assertIn(event, await runner.session_service.get_events("live"))
        saved = [event for event in events if not event.partial]
        self.assertEqual([e.role for e in saved], ["assistant", "tool", "tool", "assistant"])
        self.assertEqual(saved[0].content.text, "Start here")
        self.assertEqual(saved[0].content.tool_call[0],
                         ToolCall(tool_call_id="call_first", name="add_numbers",
                                  arguments={"a": 2, "b": 3}))
        self.assertEqual(saved[1].content.result, 5)
        self.assertEqual(saved[2].content.tool_call_id, "second")
        self.assertIn("JSON object", saved[2].content.result["error"])
        runner.cancel("live")
        self.assertEqual(await runner.session_service.get_round_status("live"), "completed")

    async def test_cancel_drains_remaining_fragments_and_saves_before_correction(self):
        runner = Runner(Agent(name="assistant"), self.config)
        generated = asyncio.Event()
        closed = asyncio.Event()

        async def model():
            try:
                for number in range(1, 6):
                    yield chunk(text=str(number), think="hidden")
                generated.set()
                await asyncio.Future()
            finally:
                closed.set()

        with patch("litellm.acompletion", side_effect=[model(), model_reply(text="Corrected")]) as llm:
            stream = runner.run("cancel", "Original")
            delivered = []
            for _ in range(3):
                delivered.append(await anext(stream))
            await generated.wait()
            runner.cancel("cancel")
            runner.cancel("cancel")
            correction = asyncio.create_task(completed(runner.run("cancel", "Correction")))
            delivered.extend([event async for event in stream])
            await correction
            self.assertTrue(closed.is_set())
            self.assertEqual([event.content.text for event in delivered], list("12345"))
            self.assertTrue(all(event.partial for event in delivered))
            self.assertEqual(llm.call_args.kwargs["messages"][-2:], [
                {"role": "assistant", "content": "12345"},
                {"role": "user", "content": "Correction"},
            ])
        interrupted, = [e for e in await runner.session_service.get_events("cancel") if e.partial]
        self.assertEqual(interrupted.content, AssistantContent(text="12345", think="hidden" * 5))
        self.assertIsNotNone(interrupted.round_id)
        self.assertEqual(interrupted.round_id, delivered[0].round_id)
        self.assertEqual(interrupted.status, "cancelled")

    async def test_failed_stream_drains_all_fragments_before_raising(self):
        runner = Runner(Agent(name="assistant"), self.config)

        async def model():
            for number in range(1, 6):
                yield chunk(text=str(number), calls=[(0, "incomplete" if number == 1 else None,
                                                       None, "{")])
            raise RuntimeError("broken stream")

        with patch("litellm.acompletion", side_effect=[model(), model_reply(text="Retried")]) as llm:
            delivered = []
            with self.assertRaisesRegex(RuntimeError, "broken stream"):
                async for event in runner.run("broken", "Original"):
                    delivered.append(event)
            self.assertEqual(await runner.session_service.get_round_status("broken"), "failed")
            await completed(runner.run("broken"))
        interrupted, = [e for e in await runner.session_service.get_events("broken") if e.partial]
        self.assertEqual(interrupted.status, "failed")
        self.assertEqual(interrupted.content.text, "12345")
        self.assertEqual(interrupted.content.text, "".join(event.content.text for event in delivered))
        self.assertEqual(interrupted.content.tool_call[0].arguments, "{" * 5)
        self.assertEqual(llm.call_args.kwargs["messages"][-1],
                         {"role": "assistant", "content": "12345"})

    async def test_truncation_and_unsaved_complete_event_report_failure(self):
        runner = Runner(Agent(name="assistant"), self.config)

        async def truncated():
            yield chunk(text="cut off")

        with patch("litellm.acompletion", return_value=truncated()):
            with self.assertRaisesRegex(RuntimeError, "without a finish reason"):
                await completed(runner.run("truncated", "Original"))
        self.assertEqual(await runner.session_service.get_round_status("truncated"), "failed")
        self.assertEqual((await runner.session_service.get_events("truncated"))[-1].content.text, "cut off")

        service = runner.session_service
        append = service.append_events

        async def save(session_id, events, **kwargs):
            if events[0].role == "assistant":
                raise OSError("save failed")
            await append(session_id, events, **kwargs)

        with patch.object(service, "append_events", side_effect=save), patch(
            "litellm.acompletion", return_value=model_reply(text="Done"),
        ):
            with self.assertRaisesRegex(OSError, "save failed"):
                async for event in runner.run("unsaved", "Original"):
                    self.assertTrue(event.partial)
        self.assertEqual(await service.get_round_status("unsaved"), "failed")
        self.assertEqual([e.role for e in await service.get_events("unsaved")], ["user"])

    async def test_unsaved_tool_request_is_neither_delivered_nor_executed(self):
        executed = []

        def remember(number: int) -> int:
            """Record a number and return it."""
            executed.append(number)
            return number

        runner = Runner(Agent(name="assistant", tools=[remember]), self.config)
        service = runner.session_service
        append = service.append_events

        async def save(session_id, events, **kwargs):
            if events[0].role == "assistant" and not events[0].partial:
                raise OSError("request save failed")
            await append(session_id, events, **kwargs)

        delivered = []
        with patch.object(service, "append_events", side_effect=save), patch(
            "litellm.acompletion",
            return_value=model_reply(calls=[("request", "remember", '{"number":1}')]),
        ):
            with self.assertRaisesRegex(OSError, "request save failed"):
                async for event in runner.run("unsaved", "Remember 1"):
                    delivered.append(event)
        self.assertTrue(delivered)
        self.assertTrue(all(event.partial for event in delivered))
        self.assertEqual(executed, [])
        history = await service.get_events("unsaved")
        self.assertFalse(any(event.role == "assistant" and not event.partial for event in history))
        self.assertEqual(await service.get_round_status("unsaved"), "failed")

    async def test_cleanup_binding_errors_preserve_original_connection_failure(self):
        runner = Runner(Agent(name="assistant"), self.config)
        service = runner.session_service
        append = service.append_events
        update = service.set_round_status
        invalid = False

        async def save_events(session_id, events, **kwargs):
            nonlocal invalid
            if invalid:
                raise RuntimeError("binding invalid")
            if events[0].role == "assistant" and not events[0].partial:
                invalid = True
                raise OSError("connection lost")
            await append(session_id, events, **kwargs)

        async def save_status(session_id, status, **kwargs):
            if invalid:
                raise RuntimeError("binding invalid")
            await update(session_id, status, **kwargs)

        delivered = []
        with (
            patch.object(service, "append_events", side_effect=save_events),
            patch.object(service, "set_round_status", side_effect=save_status),
            patch("litellm.acompletion", return_value=model_reply(text="Unsaved answer")),
        ):
            with self.assertRaisesRegex(OSError, "connection lost") as failure:
                async for event in runner.run("lost", "Question"):
                    delivered.append(event)
        self.assertTrue(delivered)
        self.assertTrue(all(event.partial for event in delivered))
        self.assertTrue(any("binding invalid" in note for note in failure.exception.__notes__))
        self.assertEqual([event.role for event in await service.get_events("lost")], ["user"])
        self.assertEqual(await service.get_round_status("lost"), "running")

    async def test_unsaved_tool_result_reports_error_and_is_not_delivered(self):
        runner = Runner(Agent(name="assistant", tools=[add_numbers]), self.config)
        service = runner.session_service
        append = service.append_events

        async def save(session_id, events, **kwargs):
            if events[0].role == "tool":
                raise OSError("result save failed")
            await append(session_id, events, **kwargs)

        delivered = []
        with patch.object(service, "append_events", side_effect=save), patch(
            "litellm.acompletion",
            return_value=model_reply(calls=[("request", "add_numbers", '{"a":1,"b":2}')]),
        ) as llm:
            with self.assertRaisesRegex(OSError, "result save failed"):
                async for event in runner.run("unsaved", "Add 1 and 2"):
                    delivered.append(event)
            llm.assert_awaited_once()
        self.assertFalse(any(event.role == "tool" for event in delivered))
        self.assertEqual([event.role for event in await service.get_events("unsaved")],
                         ["user", "assistant"])
        self.assertEqual(await service.get_round_status("unsaved"), "failed")

    async def test_final_status_save_failure_is_reported_after_answer_is_saved(self):
        runner = Runner(Agent(name="assistant"), self.config)
        service = runner.session_service
        update = service.set_round_status

        async def save(session_id, status, **kwargs):
            if status == "completed":
                raise OSError("status save failed")
            await update(session_id, status, **kwargs)

        delivered = []
        with patch.object(service, "set_round_status", side_effect=save), patch(
            "litellm.acompletion", return_value=model_reply(text="Saved answer"),
        ):
            with self.assertRaisesRegex(OSError, "status save failed"):
                async for event in runner.run("status", "Question"):
                    delivered.append(event)
        answer = (await service.get_events("status"))[-1]
        self.assertFalse(answer.partial)
        self.assertEqual(answer.content.text, "Saved answer")
        self.assertIn(answer, delivered)

    async def test_cancel_after_final_answer_save_preserves_completed_status(self):
        runner = Runner(Agent(name="assistant"), self.config)
        service = runner.session_service
        update = service.set_round_status
        saving_status = asyncio.Event()
        release = asyncio.Event()

        async def save(session_id, status, **kwargs):
            if status == "completed":
                saving_status.set()
                await release.wait()
            await update(session_id, status, **kwargs)

        with patch.object(service, "set_round_status", side_effect=save), patch(
            "litellm.acompletion", return_value=model_reply(text="Complete"),
        ):
            result = asyncio.create_task(completed(runner.run("late", "Question")))
            await asyncio.wait_for(saving_status.wait(), timeout=3)
            runner.cancel("late")
            release.set()
            answer, = await result
        self.assertEqual(answer.content.text, "Complete")
        self.assertEqual(await service.get_round_status("late"), "completed")

    async def test_cancel_waits_for_started_tool_and_records_skipped_calls(self):
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = asyncio.Event()
        executed = []

        def remember(number: int) -> int:
            """Record a number and return it."""
            executed.append(number)
            loop.call_soon_threadsafe(started.set)
            asyncio.run_coroutine_threadsafe(release.wait(), loop).result(timeout=3)
            return number

        runner = Runner(Agent(name="assistant", tools=[remember]), self.config)
        with patch("litellm.acompletion", return_value=model_reply(calls=[
            ("a", "remember", '{"number":1}'), ("b", "remember", '{"number":2}'),
        ])) as llm:
            results = asyncio.create_task(completed(runner.run("tools", "Go")))
            await asyncio.wait_for(started.wait(), timeout=3)
            runner.cancel("tools")
            release.set()
            assistant, first, second = await results
            self.assertEqual(await completed(runner.run("tools")), [])
            llm.assert_awaited_once()
        self.assertEqual(assistant.role, "assistant")
        self.assertEqual(executed, [1])
        self.assertEqual((first.content.tool_call_id, first.content.result), ("a", 1))
        self.assertEqual((second.content.tool_call_id, second.content.result),
                         ("b", {"error": "cancelled"}))
        self.assertEqual(await runner.session_service.get_round_status("tools"), "cancelled")

    async def test_cancel_is_scoped_to_user_and_session(self):
        runner = Runner(Agent(name="assistant"), self.config)
        release = asyncio.Event()
        entered = asyncio.Event()

        async def waiting_model():
            yield chunk(text="Start")
            await release.wait()
            yield chunk(text=" end", finish="stop")

        async def empty_model():
            entered.set()
            await asyncio.Future()
            yield chunk(text="unreachable")

        with patch("litellm.acompletion", side_effect=[
            waiting_model(), waiting_model(), empty_model(),
        ]):
            alice = runner.run("shared", "Go", user_id="alice")
            bob = runner.run("shared", "Go", user_id="bob")
            await anext(alice)
            await anext(bob)
            runner.cancel("other", user_id="bob")
            runner.cancel("shared", user_id="alice")
            runner.cancel("shared", user_id="alice")
            self.assertEqual([event async for event in alice], [])
            self.assertEqual(await runner.session_service.get_round_status("shared", user_id="alice"),
                             "cancelled")
            release.set()
            answer, = await completed(bob)
            self.assertEqual(answer.content.text, "Start end")
            self.assertEqual(await runner.session_service.get_round_status("shared", user_id="bob"),
                             "completed")

            result = asyncio.create_task(completed(runner.run("empty", "Go")))
            await entered.wait()
            runner.cancel("empty")
            self.assertEqual(await result, [])
            self.assertEqual([e.role for e in await runner.session_service.get_events("empty")], ["user"])
            self.assertEqual(await runner.session_service.get_round_status("empty"), "cancelled")

    async def test_cli_prints_each_delta_once_and_ctrl_c_returns_to_input(self):
        runner = Runner(Agent(name="assistant"), self.config)
        shown = asyncio.Event()
        writes = []

        def print_output(value="", **kwargs):
            writes.append(value)
            if value == "Agent > Keep":
                shown.set()

        async def interrupted():
            yield chunk(text="Keep", think="hidden")
            await shown.wait()
            signal.raise_signal(signal.SIGINT)
            await asyncio.Future()

        with (
            patch("builtins.input", side_effect=["Hello", "Continue", "/exit"]),
            patch("lgagent.__main__.print", side_effect=print_output, create=True),
            patch("litellm.acompletion", side_effect=[model_reply(text="Hello"), interrupted()]),
        ):
            await asyncio.wait_for(_chat(runner, None), timeout=3)

        self.assertEqual(writes.count("Agent > Hello"), 1)
        self.assertEqual(writes.count("Agent > Keep"), 1)
        self.assertIn("已停止本轮。", writes)
        self.assertEqual((await runner.session_service.get_events("cli"))[-1].content,
                         AssistantContent(text="Keep", think="hidden"))

    def test_event_validation_and_json_round_trip(self):
        event = AgentEvent(
            author="assistant",
            role="assistant", content=AssistantContent(text="Which number?"), round_id="round-1",
        )
        self.assertEqual(
            AgentEvent.model_validate_json(event.model_dump_json(exclude_defaults=True)), event,
        )
        with self.assertRaises(ValidationError):
            AgentEvent(author="assistant", role="tool", content=UserContent(text="wrong role"))
        with self.assertRaises(ValidationError):
            AgentEvent(author="assistant", role="assistant", content=UserContent(text="wrong content type"))
