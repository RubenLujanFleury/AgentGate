"""OpenAI chat completions wire schemas.

Every model forbids extra fields, so a field the gateway does not know is rejected
by validation and named in the error, never dropped silently.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TextContentPart(_Wire):
    type: Literal["text"]
    text: str


class FunctionCall(_Wire):
    name: str
    arguments: str


class ToolCall(_Wire):
    id: str
    type: Literal["function"] = "function"
    function: FunctionCall


class Message(_Wire):
    role: Literal["system", "user", "assistant", "tool"]
    content: str | list[TextContentPart] | None = None
    tool_calls: list[ToolCall] | None = None
    tool_call_id: str | None = None
    # Used only for conversation identity (ADR 0012): it is part of the fingerprint, so a client
    # that echoes a named assistant's name keeps its conversation. It is not sent upstream.
    name: str | None = None


class AssistantMessage(_Wire):
    role: Literal["assistant"] = "assistant"
    content: str | None = None
    tool_calls: list[ToolCall] | None = None


class FunctionDefinition(_Wire):
    name: str
    description: str | None = None
    parameters: dict[str, object] | None = None


class Tool(_Wire):
    type: Literal["function"]
    function: FunctionDefinition


class StreamOptions(_Wire):
    include_usage: bool | None = None


class ChatRequest(_Wire):
    model: str
    messages: list[Message] = Field(..., min_length=1)
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, gt=0)
    max_completion_tokens: int | None = Field(default=None, gt=0)
    stop: str | list[str] | None = None
    tools: list[Tool] | None = None
    tool_choice: str | dict[str, object] | None = None
    stream: bool | None = None
    stream_options: StreamOptions | None = None


class Usage(_Wire):
    prompt_tokens: int = Field(..., ge=0)
    completion_tokens: int = Field(..., ge=0)
    total_tokens: int = Field(..., ge=0)


class Choice(_Wire):
    index: int = Field(..., ge=0)
    message: AssistantMessage
    finish_reason: Literal["stop", "length", "tool_calls", "content_filter"] | None = None


class ChatResponse(_Wire):
    id: str
    object: Literal["chat.completion"] = "chat.completion"
    created: int = Field(..., ge=0)
    model: str
    choices: list[Choice]
    usage: Usage
