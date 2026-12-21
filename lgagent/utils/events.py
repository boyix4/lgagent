from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel, ConfigDict, JsonValue, StringConstraints, ValidationInfo, field_validator,
)


class EventModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class UserContent(EventModel):
    text: str


class ToolCall(EventModel):
    tool_call_id: str
    name: str
    # Keep invalid arguments so the tool can report the error under the same ID.
    arguments: dict[str, JsonValue] | str
    index: int | None = None


class ToolContent(ToolCall):
    result: JsonValue


class AssistantContent(EventModel):
    text: str | None = None
    think: str | None = None
    tool_call: tuple[ToolCall, ...] = ()

    def append_delta(self, delta: "AssistantContent") -> "AssistantContent":
        calls = self.tool_call
        if delta.tool_call:
            by_index = {call.index: call for call in calls}
            for fragment in delta.tool_call:
                previous = by_index.get(fragment.index)
                if previous is not None:
                    assert isinstance(previous.arguments, str) and isinstance(fragment.arguments, str)
                    fragment = fragment.model_copy(update={
                        "tool_call_id": previous.tool_call_id + fragment.tool_call_id,
                        "name": previous.name + fragment.name,
                        "arguments": previous.arguments + fragment.arguments,
                    })
                by_index[fragment.index] = fragment
            calls = tuple(by_index.values())
        return AssistantContent(
            text=(self.text or "") + delta.text if delta.text else self.text,
            think=(self.think or "") + delta.think if delta.think else self.think,
            tool_call=calls,
        )


RoundStatus = Literal["running", "completed", "cancelled", "failed"]


class AgentEvent(EventModel):
    # The sender of the event: user, agent, or tool.
    author: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    role: Literal["user", "tool", "assistant"]
    content: UserContent | ToolContent | AssistantContent
    partial: bool = False
    round_id: str | None = None
    status: Literal["cancelled", "failed"] | None = None

    @classmethod
    def from_tool_result(
        cls, call: ToolCall, result: JsonValue, *, round_id: str | None = None,
    ) -> "AgentEvent":
        return cls(
            author=call.name.strip() or "<unknown tool>", role="tool", round_id=round_id,
            content=ToolContent(**call.model_dump(), result=result),
        )

    @field_validator("content", mode="before")
    @classmethod
    def parse_content_for_role(cls, value: Any, info: ValidationInfo) -> Any:
        role = info.data.get("role")
        content_type = {
            "user": UserContent,
            "tool": ToolContent,
            "assistant": AssistantContent,
        }.get(role)
        if content_type is None:
            return value
        return content_type.model_validate(value)


def pending_tool_calls(
    events: list[AgentEvent], subagent_authors: frozenset[str] = frozenset(),
) -> tuple[ToolCall, ...]:
    results: set[tuple[str | None, str, str]] = set()
    for event in reversed(events):
        if event.partial:
            continue
        if isinstance(event.content, ToolContent):
            results.add((event.round_id, event.content.tool_call_id, event.content.name))
        elif isinstance(event.content, AssistantContent):
            if event.author in subagent_authors and not event.content.tool_call:
                continue
            return tuple(call for call in event.content.tool_call
                         if (event.round_id, call.tool_call_id, call.name) not in results)
        else:
            break
    return ()
