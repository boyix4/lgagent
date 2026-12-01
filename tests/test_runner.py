import asyncio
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

    async def test_text_and_reasoning_are_preserved_across_tool_calls(self):
        runner = Runner(Agent("Use arithmetic tools.", tools=[add_numbers]), self.config)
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
        self.assertEqual([event.role for event in runner.session_service.get_events("main")],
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

    async def test_generic_configuration_routes_tool_calls(self):
        config = RunnerConfig(llm={
            "model": "gemini/gemini-flash-latest",
            "api_base": "https://example.test",
            "json_mode": False,
            "completion_options": {"temperature": 0.2},
        })
        runner = Runner(Agent(tools=[add_numbers]), config)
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
        runner = Runner(Agent(), self.config)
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
            history = runner.session_service.get_events("shared", user_id=user.lower())
            self.assertEqual([event.content.text for event in history],
                             [f"{user}'s question", f"{user}'s answer"])
        self.assertEqual(runner.session_service.get_events("shared"), [])

    def test_legacy_provider_configuration_is_rejected(self):
        with self.assertRaises(ValidationError):
            RunnerConfig(
                llm={"provider": "openai"},
                openai={"model": "openai/gpt-4o-mini", "api_key": "test-key"},
            )

    async def test_tool_entry_and_retry_from_tool_result(self):
        executed = []

        def remember(number: int) -> int:
            """Record a number and return it."""
            executed.append(number)
            return number

        runner = Runner(Agent(tools=[remember]), self.config)
        runner.session_service.append_events("restore", [
            AgentEvent(role="user", content=UserContent(text="Remember 4")),
            AgentEvent(role="assistant", content=AssistantContent(tool_call=(
                ToolCall(tool_call_id="call_1", name="remember", arguments={"number": 4}),
            ))),
        ])
        with patch("litellm.acompletion", side_effect=[
            RuntimeError("temporary failure"),
            model_reply(text="Recorded"),
        ]) as completion:
            with self.assertRaisesRegex(RuntimeError, "temporary failure"):
                await completed(runner.run("restore"))
            self.assertEqual(runner.session_service.get_events("restore")[-1].role, "tool")
            answer, = await completed(runner.run("restore"))

        self.assertEqual(answer.content.text, "Recorded")
        self.assertEqual(executed, [4])
        self.assertTrue(all(call.kwargs["messages"][-1]["role"] == "tool"
                            for call in completion.call_args_list))

    async def test_multiple_tool_results_include_failed_calls(self):
        runner = Runner(Agent(tools=[add_numbers]), self.config)
        with patch("litellm.acompletion", side_effect=[
            model_reply(calls=[
                ("valid", "add_numbers", '{"a":4,"b":2}'),
                ("invalid", "add_numbers", "[]"),
                ("missing", "other_tool", "{}"),
            ]),
            model_reply(text="6"),
        ]) as completion:
            events = await completed(runner.run("main", "Run tools"))

        self.assertEqual([event.content.tool_call_id for event in events[1:4]],
                         ["valid", "invalid", "missing"])
        self.assertEqual(events[1].content.result, 6)
        self.assertIn("JSON object", events[2].content.result["error"])
        self.assertIn("Unknown tool", events[3].content.result["error"])
        replayed_tools = completion.call_args.kwargs["messages"][-3:]
        self.assertEqual([message["tool_call_id"] for message in replayed_tools],
                         ["valid", "invalid", "missing"])

    async def test_live_fragments_and_interleaved_calls_are_saved_in_order(self):
        runner = Runner(Agent(tools=[add_numbers]), self.config)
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
            self.assertEqual([e.role for e in runner.session_service.get_events("live")], ["user"])
            release.set()
            events = [first]
            async for event in stream:
                events.append(event)
                if not event.partial:
                    self.assertIn(event, runner.session_service.get_events("live"))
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
        self.assertEqual(runner.session_service.get_round_status("live"), "completed")

    async def test_cancel_drains_remaining_fragments_and_saves_before_correction(self):
        runner = Runner(Agent(), self.config)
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
        interrupted, = [e for e in runner.session_service.get_events("cancel") if e.partial]
        self.assertEqual(interrupted.content, AssistantContent(text="12345", think="hidden" * 5))
        self.assertIsNotNone(interrupted.round_id)
        self.assertEqual(interrupted.round_id, delivered[0].round_id)
        self.assertEqual(interrupted.status, "cancelled")

    async def test_failed_stream_drains_all_fragments_before_raising(self):
        runner = Runner(Agent(), self.config)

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
            self.assertEqual(runner.session_service.get_round_status("broken"), "failed")
            await completed(runner.run("broken"))
        interrupted, = [e for e in runner.session_service.get_events("broken") if e.partial]
        self.assertEqual(interrupted.status, "failed")
        self.assertEqual(interrupted.content.text, "12345")
        self.assertEqual(interrupted.content.text, "".join(event.content.text for event in delivered))
        self.assertEqual(interrupted.content.tool_call[0].arguments, "{" * 5)
        self.assertEqual(llm.call_args.kwargs["messages"][-1],
                         {"role": "assistant", "content": "12345"})

    async def test_truncation_and_unsaved_complete_event_report_failure(self):
        runner = Runner(Agent(), self.config)

        async def truncated():
            yield chunk(text="cut off")

        with patch("litellm.acompletion", return_value=truncated()):
            with self.assertRaisesRegex(RuntimeError, "without a finish reason"):
                await completed(runner.run("truncated", "Original"))
        self.assertEqual(runner.session_service.get_round_status("truncated"), "failed")
        self.assertEqual(runner.session_service.get_events("truncated")[-1].content.text, "cut off")

        service = runner.session_service
        append = service.append_events

        def save(session_id, events, **kwargs):
            if events[0].role == "assistant":
                raise OSError("save failed")
            append(session_id, events, **kwargs)

        with patch.object(service, "append_events", side_effect=save), patch(
            "litellm.acompletion", return_value=model_reply(text="Done"),
        ):
            with self.assertRaisesRegex(OSError, "save failed"):
                async for event in runner.run("unsaved", "Original"):
                    self.assertTrue(event.partial)
        self.assertEqual(service.get_round_status("unsaved"), "failed")
        self.assertEqual([e.role for e in service.get_events("unsaved")], ["user"])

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

        runner = Runner(Agent(tools=[remember]), self.config)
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
        self.assertEqual(runner.session_service.get_round_status("tools"), "cancelled")

    async def test_cancel_is_scoped_to_user_and_session(self):
        runner = Runner(Agent(), self.config)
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
            self.assertEqual(runner.session_service.get_round_status("shared", user_id="alice"),
                             "cancelled")
            release.set()
            answer, = await completed(bob)
            self.assertEqual(answer.content.text, "Start end")
            self.assertEqual(runner.session_service.get_round_status("shared", user_id="bob"),
                             "completed")

            result = asyncio.create_task(completed(runner.run("empty", "Go")))
            await entered.wait()
            runner.cancel("empty")
            self.assertEqual(await result, [])
            self.assertEqual([e.role for e in runner.session_service.get_events("empty")], ["user"])
            self.assertEqual(runner.session_service.get_round_status("empty"), "cancelled")

    async def test_cli_prints_each_delta_once_and_ctrl_c_returns_to_input(self):
        runner = Runner(Agent(), self.config)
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
        self.assertEqual(runner.session_service.get_events("cli")[-1].content,
                         AssistantContent(text="Keep", think="hidden"))

    def test_event_validation_and_json_round_trip(self):
        event = AgentEvent(
            role="assistant", content=AssistantContent(text="Which number?"), round_id="round-1",
        )
        self.assertEqual(
            AgentEvent.model_validate_json(event.model_dump_json(exclude_defaults=True)), event,
        )
        with self.assertRaises(ValidationError):
            AgentEvent(role="tool", content=UserContent(text="wrong role"))
        with self.assertRaises(ValidationError):
            AgentEvent(role="assistant", content=UserContent(text="wrong content type"))
