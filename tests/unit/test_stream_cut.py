"""Specs for what a backend stream reports when it is cut short (issue #18).

Run: uv run pytest tests/unit/test_stream_cut.py -q
The HTTP layer is replaced with httpx.MockTransport. No network calls happen.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from agentgate.backends.anthropic import AnthropicBackend
from agentgate.backends.fake import FakeBackend
from agentgate.core.stream import ErrorEvent, FinishEvent, StreamEvent, TextDelta, UsageEvent
from agentgate.core.types import Message, Request, TextPart, Usage

REQUEST = Request(model="m", messages=[Message(role="user", parts=[TextPart(text="hi")])])
START = {"type": "message_start", "message": {"usage": {"input_tokens": 3, "output_tokens": 1}}}
SEEN_SO_FAR = UsageEvent(usage=Usage(prompt_tokens=3, completion_tokens=1))


def _sse(*events: object) -> bytes:
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()


def _text(text: str) -> dict[str, Any]:
    return {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "text_delta", "text": text},
    }


def _collect(backend: AnthropicBackend | FakeBackend) -> list[StreamEvent]:
    async def run() -> list[StreamEvent]:
        return [event async for event in backend.stream(REQUEST)]

    return asyncio.run(run())


def _replay(*events: object) -> AnthropicBackend:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_sse(*events))

    transport = httpx.MockTransport(handler)
    return AnthropicBackend(api_key="k", client=httpx.AsyncClient(transport=transport))


class _Dropped(httpx.AsyncByteStream):
    """Sends one event, then the connection resets."""

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield _sse(START, _text("hi"))
        raise httpx.ReadError("connection reset")


def test_fake_counts_a_stream_closed_before_its_script_ends() -> None:
    backend = FakeBackend(streams=[[TextDelta(text="a"), TextDelta(text="b")]])

    async def run() -> None:
        events = backend.stream(REQUEST)
        await anext(events)
        await events.aclose()

    asyncio.run(run())

    assert backend.cut_short == 1


def test_fake_does_not_count_a_stream_read_to_the_end() -> None:
    backend = FakeBackend(streams=[[TextDelta(text="a"), FinishEvent(finish_reason="stop")]])

    _collect(backend)

    assert backend.cut_short == 0


def test_anthropic_stream_that_ends_without_message_stop_reports_usage_seen_so_far() -> None:
    events = _collect(_replay(START, _text("hi")))

    assert [type(event) for event in events] == [UsageEvent, TextDelta, ErrorEvent]
    assert events[0] == SEEN_SO_FAR


def test_anthropic_upstream_error_event_reports_usage_seen_so_far() -> None:
    error = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}

    events = _collect(_replay(START, _text("hi"), error))

    assert [type(event) for event in events] == [UsageEvent, TextDelta, ErrorEvent]
    assert events[0] == SEEN_SO_FAR


class _Undecodable(httpx.AsyncByteStream):
    """Sends one event, then fails to decode the body."""

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield _sse(START, _text("hi"))
        raise httpx.DecodingError("could not decode the body")


def test_anthropic_undecodable_stream_ends_with_error_event_and_keeps_usage_seen() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_Undecodable())

    backend = AnthropicBackend(
        api_key="k", client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )

    events = _collect(backend)

    assert [type(event) for event in events] == [UsageEvent, TextDelta, ErrorEvent]
    assert events[0] == SEEN_SO_FAR


def test_anthropic_connection_reset_mid_stream_reports_usage_seen_so_far() -> None:
    backend = AnthropicBackend(
        api_key="k",
        client=httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, stream=_Dropped())
            )
        ),
    )

    events = _collect(backend)

    assert [type(event) for event in events] == [UsageEvent, TextDelta, ErrorEvent]
    assert events[0] == SEEN_SO_FAR
