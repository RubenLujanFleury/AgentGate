"""Internal request and response types.

OpenAI and Anthropic wire formats translate to and from these.
Imports only pydantic and the standard library.
"""

from typing import Annotated, Literal

from pydantic import BaseModel, Field

FinishReason = Literal["stop", "length", "tool_calls", "content_filter"]


class TextPart(BaseModel):
    type: Literal["text"] = "text"
    text: str


class ToolCallPart(BaseModel):
    type: Literal["tool_call"] = "tool_call"
    id: str
    name: str
    # None means the arguments never arrived, because the reply was cut off or blocked.
    arguments: dict[str, object] | None


class ToolResultPart(BaseModel):
    type: Literal["tool_result"] = "tool_result"
    tool_call_id: str
    content: str


Part = Annotated[TextPart | ToolCallPart | ToolResultPart, Field(discriminator="type")]


class Message(BaseModel):
    role: Literal["system", "user", "assistant", "tool"]
    parts: list[Part] = Field(default_factory=list)


class ToolDefinition(BaseModel):
    name: str
    description: str = ""
    parameters: dict[str, object] = Field(default_factory=dict)


class Usage(BaseModel):
    prompt_tokens: int = Field(..., ge=0)
    completion_tokens: int = Field(..., ge=0)


class Request(BaseModel):
    model: str
    messages: list[Message] = Field(..., min_length=1)
    tools: list[ToolDefinition] = Field(default_factory=list)
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, gt=0)
    stop: list[str] = Field(default_factory=list)


class Response(BaseModel):
    id: str
    model: str
    created: int = Field(..., ge=0)
    message: Message
    finish_reason: FinishReason | None = None
    usage: Usage
