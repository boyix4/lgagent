from collections.abc import Iterator
from contextlib import closing
from copy import deepcopy
import json
from operator import add
from typing import Annotated, Any, Literal, TypedDict

import litellm
from langgraph.graph import END, START, StateGraph

from ..agent import Agent
from ..utils.config import RunnerConfig
from ..utils.events import AgentEvent, AssistantContent, ToolCall, ToolContent, UserContent


class LoopState(TypedDict):
    events: Annotated[list[AgentEvent], add]


TOOL_INSTRUCTION = "Use the registered functions when needed through the API's tool calls."


def _after_llm(state: LoopState) -> Literal["tool", "__end__"]:
    content = state["events"][-1].content
    if isinstance(content, AssistantContent) and content.tool_call:
        return "tool"
    return END


def _entry(state: LoopState) -> Literal["llm", "tool", "__end__"]:
    if not state["events"]:
        return END
    if state["events"][-1].role in ("user", "tool"):
        return "llm"
    return _after_llm(state)


def _as_message(event: AgentEvent) -> dict[str, Any]:
    content = event.content
    if isinstance(content, UserContent):
        return {"role": event.role, "content": content.text}
    if isinstance(content, ToolContent):
        return {
            "role": event.role,
            "tool_call_id": content.tool_call_id,
            "content": json.dumps(content.result, ensure_ascii=False, allow_nan=False),
        }
    message: dict[str, Any] = {"role": event.role, "content": content.text}
    if content.tool_call:
        message["tool_calls"] = [
            {
                "id": call.tool_call_id,
                "type": "function",
                "function": {
                    "name": call.name,
                    "arguments": (
                        json.dumps(call.arguments, ensure_ascii=False)
                        if isinstance(call.arguments, dict)
                        else call.arguments
                    ),
                },
            }
            for call in content.tool_call
        ]
    return message


def _parse_arguments(raw: str) -> dict[str, Any] | str:
    try:
        arguments = json.loads(raw)
        json.dumps(arguments, allow_nan=False)
    except ValueError:
        return raw
    return arguments if isinstance(arguments, dict) else raw


class AgentLoop:
    def __init__(self, agent: Agent, config: RunnerConfig) -> None:
        self._agent = agent
        self._config = config
        graph = StateGraph(LoopState)
        graph.add_node("llm", self._llm)
        graph.add_node("tool", self._tool)
        graph.add_conditional_edges(START, _entry)
        graph.add_conditional_edges("llm", _after_llm)
        graph.add_edge("tool", "llm")
        self._graph = graph.compile()

    def stream(self, events: list[AgentEvent]) -> Iterator[list[AgentEvent]]:
        with closing(self._graph.stream(
            {"events": events},
            {"recursion_limit": self._config.loop.recursion_limit},
            stream_mode="updates",
        )) as updates:
            for update in updates:
                for node_output in update.values():
                    yield node_output["events"]

    def _llm(self, state: LoopState) -> LoopState:
        config = self._config.llm
        instruction = TOOL_INSTRUCTION
        request_options: dict[str, Any] = deepcopy(config.completion_options)
        if config.json_mode:
            instruction += " Respond to the user with a JSON object."
            request_options["response_format"] = {"type": "json_object"}
        instruction = f"{instruction}\n\n{self._agent.instruction}".strip()
        messages = [
            {"role": "system", "content": instruction},
            *(_as_message(event) for event in state["events"]),
        ]
        tools = self._agent.tool_schemas
        if tools:
            request_options["tools"] = tools
        response = litellm.completion(
            model=config.model,
            api_key=config.api_key.get_secret_value() if config.api_key else None,
            api_base=config.api_base,
            messages=messages,
            timeout=config.timeout_seconds,
            **request_options,
        )
        choice = response.choices[0]
        if choice.finish_reason not in ("stop", "tool_calls", None):
            raise RuntimeError(f"The model stopped with {choice.finish_reason!r}")
        message = choice.message
        think = getattr(message, "reasoning_content", None)
        if not isinstance(think, str):
            think = None
        content = AssistantContent(
            text=message.content,
            think=think,
            tool_call=tuple(
                ToolCall(
                    tool_call_id=call.id,
                    name=call.function.name,
                    arguments=_parse_arguments(call.function.arguments),
                )
                for call in (message.tool_calls or ())
            ),
        )
        return {"events": [AgentEvent(role="assistant", content=content)]}

    def _tool(self, state: LoopState) -> LoopState:
        content = state["events"][-1].content
        assert isinstance(content, AssistantContent) and content.tool_call

        events = []
        for call in content.tool_call:
            try:
                tool = self._agent.tools.get(call.name)
                if tool is None:
                    raise ValueError(f"Unknown tool {call.name!r}")
                if not isinstance(call.arguments, dict):
                    raise ValueError("Tool arguments must be a JSON object")
                value = tool(**deepcopy(call.arguments))
                result = json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))
            except Exception as error:
                result = {"error": f"{type(error).__name__}: {error}"}
            events.append(AgentEvent(
                role="tool",
                content=ToolContent(**call.model_dump(), result=result),
            ))
        return {"events": events}
