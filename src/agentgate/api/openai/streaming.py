"""Write core stream events as OpenAI chat.completion.chunk server-sent events."""

import json
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing

from agentgate.api.openai.errors import error_body
from agentgate.api.openai.translate import to_wire_usage
from agentgate.core.stream import (
    ErrorEvent,
    FinishEvent,
    StreamEvent,
    TextDelta,
    ToolCallArgumentsDelta,
    ToolCallStart,
    UsageEvent,
)
from agentgate.core.types import FinishReason, Usage


async def chat_completion_sse(
    first: StreamEvent,
    rest: AsyncGenerator[StreamEvent, None],
    *,
    completion_id: str,
    model: str,
    include_usage: bool,
    on_end: Callable[[int, Usage | None], Awaitable[None]],
) -> AsyncGenerator[str, None]:
    """Yield the response body. `first` was already read from `rest` by the caller.

    A clean stream ends with `[DONE]`. A failed one ends with an error object instead.
    `on_end` gets the status and usage. It runs before the closing events are sent, because
    clients hang up as soon as they read `[DONE]`, and that can cancel this generator.
    """
    head: dict[str, object] = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
    }

    def chunk(delta: dict[str, object], finish_reason: FinishReason | None = None) -> str:
        choice = {"index": 0, "delta": delta, "finish_reason": finish_reason}
        # OpenAI sends usage: null on these chunks when the client asked for usage.
        usage = {"usage": None} if include_usage else {}
        return _sse({**head, "choices": [choice], **usage})

    status = 200
    usage: Usage | None = None
    closing: list[str] = []
    try:
        async with aclosing(rest):
            # content is null for a tool-only reply, as in to_wire_response.
            content = None if isinstance(first, ToolCallStart) else ""
            yield chunk({"role": "assistant", "content": content})
            event = first
            while True:
                match event:
                    case TextDelta():
                        yield chunk({"content": event.text})
                    case ToolCallStart() | ToolCallArgumentsDelta():
                        yield chunk({"tool_calls": [_tool_call_delta(event)]})
                    case UsageEvent():
                        usage = event.usage
                    case FinishEvent():
                        closing.append(chunk({}, event.finish_reason))
                        if include_usage and usage is not None:
                            totals = to_wire_usage(usage).model_dump()
                            closing.append(_sse({**head, "choices": [], "usage": totals}))
                        closing.append("data: [DONE]\n\n")
                        break
                    case ErrorEvent():
                        status = 502
                        closing.append(_sse(error_body(event.message, "api_error", None)))
                        break
                event = await anext(rest)
    except Exception:
        status = 500
        raise
    finally:
        await on_end(status, usage)
    for line in closing:
        yield line


def _tool_call_delta(event: ToolCallStart | ToolCallArgumentsDelta) -> dict[str, object]:
    if isinstance(event, ToolCallStart):
        return {
            "index": event.index,
            "id": event.id,
            "type": "function",
            "function": {"name": event.name, "arguments": ""},
        }
    return {"index": event.index, "function": {"arguments": event.arguments}}


def _sse(payload: dict[str, object]) -> str:
    # json.dumps escapes every line break, so the payload is always one data line.
    return f"data: {json.dumps(payload, separators=(',', ':'))}\n\n"
