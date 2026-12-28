"""Write core stream events as OpenAI chat.completion.chunk server-sent events.

Upstream events go through a bounded send buffer. A pump task reads the backend stream into
the buffer, and the writer drains it. If the buffer stays full with no event taken for
`send_stall_seconds`, the client is stalled: the upstream call is cancelled and the cut is
logged. See ADR 0006.
"""

import asyncio
import json
import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing

import anyio
from starlette.responses import StreamingResponse
from starlette.types import Message, Send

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

logger = logging.getLogger("agentgate.stream")

# 499 is the de facto code for "client closed request". The gateway uses it when the client
# left, or fell too far behind, so the ledger shows who ended the stream.
CLIENT_CLOSED = 499
SEND_BUFFER_EVENTS = 256
# How long the buffer may stay full before the client counts as stalled. A client that keeps
# reading, however slowly, is never cut: each read frees a slot and resets the wait.
SEND_STALL_SECONDS = 10.0


class _SendStalled(Exception):
    """Raised out of a send that stayed blocked for the stall limit."""


class CancellingStreamingResponse(StreamingResponse):
    """A StreamingResponse that closes its body when sending stops, even on a disconnect.

    Starlette drops the body iterator without closing it when a send fails or the task is
    cancelled. Without this, the upstream call stays open until garbage collection.

    A send that stays blocked for `SEND_STALL_SECONDS` is a stalled client: the response ends,
    and closing the body cancels upstream and writes the ledger row. The pump cannot do this
    alone, because the writer is the one blocked in the send.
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
                "slow client: a send stayed blocked for %.1f s, cancelling upstream %s",
                SEND_STALL_SECONDS,
                self._completion_id,
            )
        finally:
            with anyio.CancelScope(shield=True):
                await self._body.aclose()


async def chat_completion_sse(
    head: list[StreamEvent],
    rest: AsyncGenerator[StreamEvent, None],
    *,
    completion_id: str,
    model: str,
    include_usage: bool,
    on_end: Callable[[int, Usage | None, bool], Awaitable[None]],
    is_disconnected: Callable[[], Awaitable[bool]],
    send_buffer_events: int = SEND_BUFFER_EVENTS,
    send_stall_seconds: float = SEND_STALL_SECONDS,
) -> AsyncGenerator[str, None]:
    """Yield the response body. `head` holds the events the caller already read from `rest`.

    A clean stream ends with `[DONE]`. A failed one ends with an error object instead, and a
    cut one (client gone, or stalled) ends without a closing line.
    `on_end` gets the status, the usage seen, and whether the stream was cut short. It runs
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
    buffer: asyncio.Queue[StreamEvent | None] = asyncio.Queue()  # None marks the pump's end
    room = asyncio.Semaphore(send_buffer_events)  # one slot per event not yet written out
    for head_event in head:
        await room.acquire()  # head is a few events, so this never waits
        buffer.put_nowait(head_event)
    pump = asyncio.create_task(
        _pump(rest, buffer, room, send_buffer_events, send_stall_seconds, completion_id)
    )

    status = 200
    partial = False
    usage: Usage | None = None
    closing: list[str] = []
    try:
        # content is null for a tool-only reply, as in to_wire_response.
        content = None if isinstance(opening, ToolCallStart) else ""
        yield chunk({"role": "assistant", "content": content})
        while True:
            if await is_disconnected():
                status, partial = CLIENT_CLOSED, True
                logger.info("client disconnected, cancelling upstream %s", completion_id)
                break
            event = await buffer.get()
            if event is None:
                if await pump:
                    status, partial = CLIENT_CLOSED, True
                break
            room.release()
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
                        closing.append(_sse({**head_obj, "choices": [], "usage": totals}))
                    closing.append("data: [DONE]\n\n")
                    break
                case ErrorEvent():
                    status, partial = 502, True
                    closing.append(_sse(error_body(event.message, "api_error", None)))
                    break
    except (GeneratorExit, asyncio.CancelledError):
        # Starlette closes or cancels the body when the client leaves, so this is a disconnect.
        status, partial = CLIENT_CLOSED, True
        raise
    except Exception:
        status, partial = 500, True
        raise
    finally:
        with anyio.CancelScope(shield=True):
            pump.cancel()
            await asyncio.gather(pump, return_exceptions=True)
            await rest.aclose()
            # Usage the upstream sent after the writer's last read is still in the buffer.
            while not buffer.empty():
                pending = buffer.get_nowait()
                if isinstance(pending, UsageEvent):
                    usage = pending.usage
            await on_end(status, usage, partial)
    for line in closing:
        yield line


async def _pump(
    rest: AsyncGenerator[StreamEvent, None],
    buffer: asyncio.Queue[StreamEvent | None],
    room: asyncio.Semaphore,
    bound: int,
    stall_seconds: float,
    completion_id: str,
) -> bool:
    """Move upstream events into the send buffer. Returns True if the client stalled.

    When the buffer is full the pump waits for the writer to take an event. If no slot frees
    for `stall_seconds`, the upstream call is closed here, not when the writer finishes,
    because the writer may be blocked in a send to the stalled client.
    """
    try:
        async with aclosing(rest):
            async for event in rest:
                try:
                    await asyncio.wait_for(room.acquire(), timeout=stall_seconds)
                except TimeoutError:
                    logger.warning(
                        "slow client: send buffer of %d events stayed full for %.1f s, "
                        "cancelling upstream %s",
                        bound,
                        stall_seconds,
                        completion_id,
                    )
                    return True
                buffer.put_nowait(event)
        return False
    finally:
        buffer.put_nowait(None)  # the queue is unbounded, so this never blocks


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
