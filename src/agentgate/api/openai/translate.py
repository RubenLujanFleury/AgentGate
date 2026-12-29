"""Translate OpenAI chat completion wire types to and from the internal core model."""

import json

from agentgate.api.openai.schemas import (
    AssistantMessage,
    ChatRequest,
    ChatResponse,
    Choice,
    FunctionCall,
    TextContentPart,
    Tool,
    ToolCall,
    Usage,
)
from agentgate.api.openai.schemas import Message as WireMessage
from agentgate.core.errors import RequestRejected
from agentgate.core.types import (
    Message,
    Part,
    Request,
    Response,
    TextPart,
    ToolCallPart,
    ToolDefinition,
    ToolResultPart,
)
from agentgate.core.types import Usage as CoreUsage


def to_core_request(request: ChatRequest) -> Request:
    """Map a validated OpenAI request to the core model. Raises RequestRejected if unsupported."""
    if request.tool_choice not in (None, "auto"):
        raise RequestRejected("tool_choice", "only tool_choice 'auto' is supported for now")
    if request.stream_options is not None and not request.stream:
        raise RequestRejected("stream_options", "stream_options needs stream: true")
    if request.max_tokens is not None and request.max_completion_tokens is not None:
        raise RequestRejected(
            "max_completion_tokens", "send max_tokens or max_completion_tokens, not both"
        )

    max_tokens = (
        request.max_tokens if request.max_tokens is not None else request.max_completion_tokens
    )
    stop = [request.stop] if isinstance(request.stop, str) else (request.stop or [])
    return Request(
        model=request.model,
        messages=[_to_core_message(m) for m in request.messages],
        temperature=request.temperature,
        max_tokens=max_tokens,
        stop=stop,
        tools=[_to_core_tool(tool) for tool in request.tools or []],
    )


def to_wire_response(response: Response) -> ChatResponse:
    """Map a core response to the OpenAI chat completion shape."""
    text = "".join(p.text for p in response.message.parts if isinstance(p, TextPart))
    calls = [
        ToolCall(
            id=p.id,
            function=FunctionCall(
                name=p.name,
                arguments="" if p.arguments is None else json.dumps(p.arguments),
            ),
        )
        for p in response.message.parts
        if isinstance(p, ToolCallPart)
    ]
    # OpenAI sends content: null when the reply is only tool calls.
    message = AssistantMessage(
        content=None if calls and not text else text,
        tool_calls=calls or None,
    )
    return ChatResponse(
        id=response.id,
        created=response.created,
        model=response.model,
        choices=[Choice(index=0, message=message, finish_reason=response.finish_reason)],
        usage=to_wire_usage(response.usage),
    )


def to_wire_usage(usage: CoreUsage) -> Usage:
    return Usage(
        prompt_tokens=usage.prompt_tokens,
        completion_tokens=usage.completion_tokens,
        total_tokens=usage.prompt_tokens + usage.completion_tokens,
    )


def _to_core_message(message: WireMessage) -> Message:
    if message.role == "tool":
        if message.tool_call_id is None:
            raise RequestRejected("tool_call_id", "tool messages need tool_call_id")
        return Message(
            role="tool",
            parts=[
                ToolResultPart(
                    tool_call_id=message.tool_call_id,
                    content=_content_text(message.content),
                )
            ],
        )

    parts: list[Part] = []
    if isinstance(message.content, str):
        parts.append(TextPart(text=message.content))
    elif isinstance(message.content, list):
        parts.extend(TextPart(text=part.text) for part in message.content)
    for call in message.tool_calls or []:
        parts.append(_to_core_tool_call(call))
    return Message(role=message.role, parts=parts)


def _to_core_tool(tool: Tool) -> ToolDefinition:
    return ToolDefinition(
        name=tool.function.name,
        description=tool.function.description or "",
        parameters=tool.function.parameters or {},
    )


def _to_core_tool_call(call: ToolCall) -> ToolCallPart:
    try:
        arguments = json.loads(call.function.arguments or "{}")
    except json.JSONDecodeError:
        raise RequestRejected(
            "tool_calls", f"arguments for tool call {call.id} are not valid JSON"
        ) from None
    if not isinstance(arguments, dict):
        raise RequestRejected("tool_calls", f"arguments for tool call {call.id} must be an object")
    return ToolCallPart(id=call.id, name=call.function.name, arguments=arguments)


def _content_text(content: str | list[TextContentPart] | None) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    return "".join(part.text for part in content)
