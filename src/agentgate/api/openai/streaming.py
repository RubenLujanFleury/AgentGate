"""Write core stream events as OpenAI chat.completion.chunk server-sent events.

The writer reads the backend stream directly. A send that stays blocked for
`SEND_STALL_SECONDS` is a stalled client: the response ends, the upstream call is cancelled,
and the cut is logged. See ADR 0006.
"""

import asyncio
import json
import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import ExitStack, suppress
from typing import Protocol

import anyio
from starlette.responses import StreamingResponse
from starlette.types import Message, Send

from agentgate.api.openai.errors import BACKEND_TIMEOUT_MESSAGE, error_body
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
from agentgate.observability.recorder import AttributeValue, NoopRecorder, Recorder

logger = logging.getLogger("agentgate.stream")

# 499 is the de facto code for "client closed request". The gateway uses it when the client
# left or stalled, so the ledger shows who ended the stream.
CLIENT_CLOSED = 499
# How long one send may stay blocked before the client counts as stalled. A send that stays
# blocked for this long ends the response.
SEND_STALL_SECONDS = 10.0


class EventStream(Protocol):
    """What the writer reads: a backend stream, or a wrapper whose aclose() closes it."""

    def __anext__(self) -> Awaitable[StreamEvent]: ...

    def aclose(self) -> Awaitable[None]: ...


class _SendStalled(Exception):
    """Raised out of a send that stayed blocked for the stall limit."""


class CancellingStreamingResponse(StreamingResponse):
    """A StreamingResponse that closes its body when sending stops, even on a disconnect.

    Starlette drops the body iterator without closing it when a send fails or the task is
    cancelled. Without this, the upstream call stays open until garbage collection.

    A send that stays blocked for `SEND_STALL_SECONDS` is a stalled client: the response ends,
    and closing the body cancels upstream and writes the ledger row.
    """

    def __init__(
        self, content: AsyncGenerator[str, None], media_type: str, completion_id: str
    ) -> None:
        super().__init__(content, media_type=media_type)
        self._body = content
        self._completion_id = completion_id

    async def stream_response(self, send: Send) -> None:
        async def bounded_send(message: Message) -> None:
            with anyio.move_on_after(SEND_STALL_SECONDS) as timer:
                await send(message)
            if timer.cancelled_caught:
                raise _SendStalled

        try:
            await super().stream_response(bounded_send)
        except _SendStalled:
            logger.warning(
                "agent timed out: slow client, a send stayed blocked for %.1f s, "
                "cancelling upstream %s",
                SEND_STALL_SECONDS,
                self._completion_id,
            )
            # Thrown into the writer, not only closed, so the row records this cut as the agent's.
            with anyio.CancelScope(shield=True), suppress(_SendStalled):
                await self._body.athrow(_SendStalled())
        finally:
            with anyio.CancelScope(shield=True):
                await self._body.aclose()


async def chat_completion_sse(
    head: list[StreamEvent],
    rest: EventStream,
    *,
    completion_id: str,
    model: str,
    include_usage: bool,
    on_end: Callable[[int, Usage | None, bool, str | None, str | None], Awaitable[None]],
    is_disconnected: Callable[[], Awaitable[bool]],
    recorder: Recorder | None = None,
    span_attributes: Mapping[str, AttributeValue] | None = None,
) -> AsyncGenerator[str, None]:
    """Yield the response body. `head` holds the events the caller already read from `rest`.

    The "stream" span opens on the first read and ends when this generator finishes, so it
    covers the whole stream. It records usage, finish reason, and whether the stream was cut.

    A clean stream ends with `[DONE]`. A failed one ends with an error object instead, and a
    cut one (client gone, or stalled) ends without a closing line.
    `on_end` gets the status, the usage seen, whether the stream was cut short, the outcome
    ("error" when the client stalled, None otherwise), and the failure's error type when the
    upstream or the writer failed ("BackendTimeout", "BackendError" or "internal"). It runs
    before the closing events are sent, because clients hang up as soon as they read `[DONE]`,
    and that can cancel this generator.
    """
    head_obj: dict[str, object] = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
    }

    def chunk(delta: dict[str, object], finish_reason: FinishReason | None = None) -> str:
        choice = {"index": 0, "delta": delta, "finish_reason": finish_reason}
        # OpenAI sends usage: null on these chunks when the client asked for usage.
        usage_field = {"usage": None} if include_usage else {}
        return _sse({**head_obj, "choices": [choice], **usage_field})

    opening = next((event for event in head if not isinstance(event, UsageEvent)), None)
    usage: Usage | None = None
    for head_event in head:  # head was read before the response started, so its usage counts
        if isinstance(head_event, UsageEvent):
            usage = head_event.usage
    head_events = iter(head)
    status = 200
    partial = False
    outcome: str | None = None
    finish_reason: FinishReason | None = None
    failure: str | None = None
    closing: list[str] = []
    spans = ExitStack()
    stream_span = spans.enter_context((recorder or NoopRecorder()).span("stream", span_attributes))
    try:
        # content is null for a tool-only reply, as in to_wire_response.
        content = None if isinstance(opening, ToolCallStart) else ""
        yield chunk({"role": "assistant", "content": content})
        while True:
            if await is_disconnected():
                status, partial = CLIENT_CLOSED, True
                logger.info("client disconnected, cancelling upstream %s", completion_id)
                break
            event = next(head_events, None)
            if event is None:
                event = await anext(rest, None)
            if event is None:
                break  # the upstream ended
            match event:
                case TextDelta():
                    yield chunk({"content": event.text})
                case ToolCallStart() | ToolCallArgumentsDelta():
                    yield chunk({"tool_calls": [_tool_call_delta(event)]})
                case UsageEvent():
                    usage = event.usage
                case FinishEvent():
                    finish_reason = event.finish_reason
                    closing.append(chunk({}, event.finish_reason))
                    if include_usage and usage is not None:
                        totals = to_wire_usage(usage).model_dump()
                        closing.append(_sse({**head_obj, "choices": [], "usage": totals}))
                    closing.append("data: [DONE]\n\n")
                    break
                case ErrorEvent():
                    status, partial = 502, True
                    failure = "BackendTimeout" if event.timeout else "BackendError"
                    if event.timeout:
                        # The status is already sent as 200, so the code is the only signal.
                        body = error_body(BACKEND_TIMEOUT_MESSAGE, "api_error", "backend_timeout")
                        closing.append(_sse(body))
                    else:
                        closing.append(_sse(error_body(event.message, "api_error", None)))
                    break
    except (GeneratorExit, asyncio.CancelledError):
        # Starlette closes or cancels the body when the client leaves, so this is a disconnect.
        status, partial = CLIENT_CLOSED, True
        raise
    except _SendStalled:
        # The response threw the stall in. Recorded as an agent timeout: status 499, outcome error.
        status, partial, outcome = CLIENT_CLOSED, True, "error"
        raise
    except Exception:
        status, partial, failure = 500, True, "internal"
        raise
    finally:
        try:
            with anyio.CancelScope(shield=True):
                await rest.aclose()
                if usage is not None:
                    stream_span.set_attribute("gen_ai.usage.input_tokens", usage.prompt_tokens)
                    stream_span.set_attribute("gen_ai.usage.output_tokens", usage.completion_tokens)
                if finish_reason is not None:
                    stream_span.set_attribute("gen_ai.response.finish_reason", finish_reason)
                stream_span.set_attribute("stream.status", status)
                stream_span.set_attribute("stream.cut", partial)
                await on_end(status, usage, partial, outcome, failure)
        finally:
            spans.close()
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
