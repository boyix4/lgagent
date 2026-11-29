from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, JsonValue, ValidationInfo, field_validator


class EventModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class UserContent(EventModel):
    text: str


class ToolCall(EventModel):
    tool_call_id: str
    name: str
    # Keep invalid arguments so the tool can report the error under the same ID.
    arguments: dict[str, JsonValue] | str


class ToolContent(ToolCall):
    result: JsonValue


class AssistantContent(EventModel):
    text: str | None = None
    think: str | None = None
    tool_call: tuple[ToolCall, ...] = ()


class AgentEvent(EventModel):
    role: Literal["user", "tool", "assistant"]
    content: UserContent | ToolContent | AssistantContent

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
