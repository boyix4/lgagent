import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from copy import deepcopy
import json
from operator import add
from typing import Annotated, Any, Literal, TypedDict

import litellm
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

from ..agent import Agent
from ..tool.mcp import MCP_TOOL_NAMES, MCPManager, SessionKey
from ..utils.config import RunnerConfig
from ..utils.events import (
    AgentEvent, AssistantContent, ToolCall, ToolContent, UserContent, pending_tool_calls,
)
from ..utils.prompt import assemble_prompt


class LoopState(TypedDict):
    events: Annotated[list[AgentEvent], add]


class LoopContext(TypedDict):
    cancelled: asyncio.Event
    publish: Callable[[AgentEvent], Awaitable[AgentEvent]]
    mcp: MCPManager
    session_key: SessionKey


def _after_llm(state: LoopState) -> Literal["tool", "__end__"]:
    event = state["events"][-1]
    if not event.partial and isinstance(event.content, AssistantContent) and event.content.tool_call:
        return "tool"
    return END


def _entry(state: LoopState) -> Literal["llm", "tool", "__end__"]:
    events = state["events"]
    if pending_tool_calls(events):
        return "tool"
    if events and (events[-1].role in ("user", "tool") or events[-1].partial):
        return "llm"
    return END


def _as_message(event: AgentEvent) -> dict[str, Any]:
    content = event.content
    if event.partial and isinstance(content, AssistantContent):
        return {"role": "assistant", "content": content.text or ""}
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
        graph = StateGraph(LoopState, context_schema=LoopContext)
        graph.add_node("llm", self._llm)
        graph.add_node("tool", self._tool)
        graph.add_conditional_edges(START, _entry)
        graph.add_conditional_edges("llm", _after_llm)
        graph.add_edge("tool", "llm")
        self._graph = graph.compile()

    async def stream(
        self,
        events: list[AgentEvent],
        *,
        cancelled: asyncio.Event,
        publish: Callable[[AgentEvent], Awaitable[AgentEvent]],
        mcp: MCPManager,
        session_key: SessionKey,
    ) -> AsyncIterator[AgentEvent]:
        async with aclosing(self._graph.astream(
            {"events": events},
            {"recursion_limit": self._config.loop.recursion_limit},
            context=LoopContext(cancelled=cancelled, publish=publish, mcp=mcp, session_key=session_key),
            stream_mode="custom",
        )) as stream:
            async for event in stream:
                yield event

    async def _llm(self, state: LoopState, runtime: Runtime[LoopContext]) -> LoopState:
        cancelled = runtime.context["cancelled"]
        if cancelled.is_set():
            return {"events": []}

        model = asyncio.create_task(self._read_model(state["events"], runtime))
        stop = asyncio.create_task(cancelled.wait())
        try:
            await asyncio.wait((model, stop), return_when=asyncio.FIRST_COMPLETED)
            if cancelled.is_set():
                return {"events": []}
            event = await runtime.context["publish"](
                AgentEvent(author=self._agent.name, role="assistant", content=model.result()),
            )
            runtime.stream_writer(event)
            return {"events": [event]}
        finally:
            model.cancel()
            stop.cancel()
            await asyncio.gather(model, stop, return_exceptions=True)

    async def _read_model(
        self, history: list[AgentEvent], runtime: Runtime[LoopContext],
    ) -> AssistantContent:
        config = self._config.llm
        system_prompt = assemble_prompt(
            instruction=self._agent.instruction,
            name=self._agent.name,
            description=self._agent.description,
            json_mode=config.json_mode,
            mcp_catalog=self._agent.mcp_tools.values(),
        )
        request_options: dict[str, Any] = deepcopy(config.completion_options)
        if config.json_mode:
            request_options["response_format"] = {"type": "json_object"}
        messages = [
            {"role": "system", "content": system_prompt},
            *(_as_message(event) for event in history),
        ]
        tools = self._agent.tool_schemas
        if tools:
            request_options["tools"] = tools
        publish = runtime.context["publish"]
        cancelled = runtime.context["cancelled"]
        content = AssistantContent()
        finished = False
        response = await litellm.acompletion(
            model=config.model,
            api_key=config.api_key.get_secret_value() if config.api_key else None,
            api_base=config.api_base,
            messages=messages,
            timeout=config.timeout_seconds,
            stream=True,
            **request_options,
        )
        async with aclosing(response) as stream:
            async for chunk in stream:
                if cancelled.is_set():
                    break
                choice = next((choice for choice in chunk.choices if choice.index == 0), None)
                if choice is None:
                    continue
                delta = choice.delta
                fragment = AssistantContent(
                    text=delta.content or None,
                    think=getattr(delta, "reasoning_content", None) or None,
                    tool_call=tuple(
                        ToolCall(
                            index=call.index,
                            tool_call_id=call.id or "",
                            name=call.function.name or "",
                            arguments=call.function.arguments or "",
                        )
                        for call in (delta.tool_calls or ())
                    ),
                )
                if fragment.text or fragment.think or fragment.tool_call:
                    content = content.append_delta(fragment)
                    runtime.stream_writer(await publish(
                        AgentEvent(author=self._agent.name, role="assistant", content=fragment,
                                   partial=True),
                    ))
                if choice.finish_reason:
                    if choice.finish_reason not in ("stop", "tool_calls"):
                        raise RuntimeError(f"The model stopped with {choice.finish_reason!r}")
                    finished = True

        if not finished:
            raise RuntimeError("The model stream ended without a finish reason")
        calls = tuple(
            ToolCall(
                tool_call_id=call.tool_call_id,
                name=call.name,
                arguments=_parse_arguments(call.arguments),
            )
            for call in sorted(content.tool_call, key=lambda call: call.index or 0)
        )
        ids = {call.tool_call_id for call in calls}
        if "" in ids or len(ids) != len(calls):
            raise RuntimeError("The model returned missing or duplicate tool call IDs")
        return content.model_copy(update={"tool_call": calls})

    async def _tool(self, state: LoopState, runtime: Runtime[LoopContext]) -> LoopState:
        publish = runtime.context["publish"]
        cancelled = runtime.context["cancelled"]
        events = []
        for call in pending_tool_calls(state["events"]):
            if cancelled.is_set():
                result = {"error": "cancelled"}
            else:
                try:
                    if not isinstance(call.arguments, dict):
                        raise ValueError("Tool arguments must be a JSON object")
                    if self._agent.mcp_tools and call.name in MCP_TOOL_NAMES:
                        value = await runtime.context["mcp"].execute(
                            runtime.context["session_key"], call.name, deepcopy(call.arguments),
                        )
                    else:
                        tool = self._agent.tools.get(call.name)
                        if tool is None:
                            raise ValueError(f"Unknown tool {call.name!r}")
                        value = await asyncio.to_thread(tool, **deepcopy(call.arguments))
                    result = json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))
                except Exception as error:
                    while isinstance(error, ExceptionGroup) and len(error.exceptions) == 1:
                        error = error.exceptions[0]
                    result = {"error": f"{type(error).__name__}: {error}"}
            event = await publish(AgentEvent(
                author=self._agent.name, role="tool",
                content=ToolContent(**call.model_dump(), result=result),
            ))
            if (
                self._agent.mcp_tools and call.name == "load_mcp_tools"
                and isinstance(result, dict) and "error" not in result and "tools" in result
            ):
                runtime.context["mcp"].remember_loaded(runtime.context["session_key"], result)
            events.append(event)
            runtime.stream_writer(event)
        return {"events": events}
