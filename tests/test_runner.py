from unittest import TestCase
from unittest.mock import patch

from litellm import ModelResponse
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
from lgagent.__main__ import add_numbers


def model_reply(*, text=None, calls=(), think=None):
    return ModelResponse(choices=[{
        "index": 0,
        "finish_reason": "tool_calls" if calls else "stop",
        "message": {
            "role": "assistant",
            "content": text,
            "reasoning_content": think,
            "tool_calls": [
                {"id": call_id, "type": "function", "function": {"name": name, "arguments": args}}
                for call_id, name, args in calls
            ] or None,
        },
    }])


class RunnerTests(TestCase):
    def setUp(self):
        self.config = RunnerConfig(llm={
            "model": "deepseek/deepseek-flash",
            "api_key": "test-key",
            "api_base": "https://api.deepseek.com",
            "completion_options": {"extra_body": {"thinking": {"type": "disabled"}}},
        })

    def test_text_and_reasoning_are_preserved_across_tool_calls(self):
        runner = Runner(Agent("Use arithmetic tools.", tools=[add_numbers]), self.config)
        with patch("litellm.completion", side_effect=[
            model_reply(text="What is the second number?", think="Need a second operand."),
            model_reply(
                text="I'll add both numbers.\n",
                calls=[("call_1", "add_numbers", '{"a":2,"b":3}')],
                think="Add the operands.",
            ),
            model_reply(text="The sum is **5**.\n", think="The sum is five."),
        ]) as completion:
            question, = runner.run("main", "Add 2 to a number")
            self.assertEqual(question.content.text, "What is the second number?")
            self.assertEqual(question.content.think, "Need a second operand.")
            self.assertEqual(runner.run("main"), [])
            self.assertEqual(runner.run("other"), [])
            events = runner.run("main", "3")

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

    def test_generic_configuration_routes_tool_calls(self):
        config = RunnerConfig(llm={
            "model": "gemini/gemini-flash-latest",
            "api_base": "https://example.test",
            "json_mode": False,
            "completion_options": {"temperature": 0.2},
        })
        runner = Runner(Agent(tools=[add_numbers]), config)
        with patch("litellm.completion", side_effect=[
            model_reply(calls=[("call_1", "add_numbers", '{"a":3,"b":4}')]),
            model_reply(text="7"),
        ]) as completion:
            events = runner.run("main", "Add 3 and 4")

        self.assertIsNone(events[0].content.text)
        self.assertEqual(events[-1].content.text, "7")
        for call in completion.call_args_list:
            self.assertEqual(call.kwargs["model"], "gemini/gemini-flash-latest")
            self.assertEqual(call.kwargs["api_base"], "https://example.test")
            self.assertEqual(call.kwargs["temperature"], 0.2)
            self.assertIsNone(call.kwargs["api_key"])
            self.assertNotIn("response_format", call.kwargs)
            self.assertNotIn("extra_body", call.kwargs)
        self.assertEqual(completion.call_args.kwargs["messages"][-1]["content"], "7")

    def test_users_with_same_session_id_have_independent_history_and_retry(self):
        runner = Runner(Agent(), self.config)
        with patch("litellm.completion", side_effect=[
            RuntimeError("temporary failure"),
            model_reply(text="Bob's answer"),
            model_reply(text="Alice's answer"),
        ]) as completion:
            with self.assertRaisesRegex(RuntimeError, "temporary failure"):
                runner.run("shared", "Alice's question", user_id="alice")
            self.assertEqual(runner.run("shared", user_id="bob"), [])
            runner.run("shared", "Bob's question", user_id="bob")
            runner.run("shared", user_id="alice")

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

    def test_tool_entry_and_retry_from_tool_result(self):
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
        with patch("litellm.completion", side_effect=[
            RuntimeError("temporary failure"),
            model_reply(text="Recorded"),
        ]) as completion:
            with self.assertRaisesRegex(RuntimeError, "temporary failure"):
                runner.run("restore")
            self.assertEqual(runner.session_service.get_events("restore")[-1].role, "tool")
            answer, = runner.run("restore")

        self.assertEqual(answer.content.text, "Recorded")
        self.assertEqual(executed, [4])
        self.assertTrue(all(call.kwargs["messages"][-1]["role"] == "tool"
                            for call in completion.call_args_list))

    def test_multiple_tool_results_include_failed_calls(self):
        runner = Runner(Agent(tools=[add_numbers]), self.config)
        with patch("litellm.completion", side_effect=[
            model_reply(calls=[
                ("valid", "add_numbers", '{"a":4,"b":2}'),
                ("invalid", "add_numbers", "[]"),
                ("missing", "other_tool", "{}"),
            ]),
            model_reply(text="6"),
        ]) as completion:
            events = runner.run("main", "Run tools")

        self.assertEqual([event.content.tool_call_id for event in events[1:4]],
                         ["valid", "invalid", "missing"])
        self.assertEqual(events[1].content.result, 6)
        self.assertIn("JSON object", events[2].content.result["error"])
        self.assertIn("Unknown tool", events[3].content.result["error"])
        replayed_tools = completion.call_args.kwargs["messages"][-3:]
        self.assertEqual([message["tool_call_id"] for message in replayed_tools],
                         ["valid", "invalid", "missing"])

    def test_event_validation_and_json_round_trip(self):
        event = AgentEvent(role="assistant", content=AssistantContent(text="Which number?"))
        self.assertEqual(
            AgentEvent.model_validate_json(event.model_dump_json(exclude_defaults=True)), event,
        )
        with self.assertRaises(ValidationError):
            AgentEvent(role="tool", content=UserContent(text="wrong role"))
        with self.assertRaises(ValidationError):
            AgentEvent(role="assistant", content=UserContent(text="wrong content type"))
