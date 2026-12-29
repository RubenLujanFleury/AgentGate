"""Specs for Backend.stream on each backend.

Run: uv run pytest tests/unit/test_stream.py -q
The HTTP layer is replaced with httpx.MockTransport. No network calls happen.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest

from agentgate.backends.anthropic import AnthropicBackend
from agentgate.backends.base import Backend
from agentgate.backends.fake import FakeBackend
from agentgate.core.errors import BackendError
from agentgate.core.stream import (
    ErrorEvent,
    FinishEvent,
    StreamEvent,
    TextDelta,
    ToolCallArgumentsDelta,
    ToolCallStart,
    UsageEvent,
)
from agentgate.core.types import Message, Request, TextPart, Usage

API_KEY = "sk-test-secret-key"
REQUEST = Request(model="m", messages=[Message(role="user", parts=[TextPart(text="hi")])])
# Copied from the tool-use example in Anthropic's streaming docs, with some text deltas cut.
FIXTURE = Path(__file__).parent.parent / "fixtures" / "anthropic_stream_tool_use.sse"
FIXTURE_EVENTS: list[StreamEvent] = [
    UsageEvent(usage=Usage(prompt_tokens=472, completion_tokens=2)),  # message_start
    TextDelta(text="Okay"),
    TextDelta(text=","),
    TextDelta(text=" let"),
    TextDelta(text="'s"),
    TextDelta(text=" check"),
    # The first tool call is index 0, although it is Anthropic's content block 1.
    ToolCallStart(index=0, id="toolu_01T1x1fJ34qAmk2tNTrN7Up6", name="get_weather"),
    ToolCallArgumentsDelta(index=0, arguments='{"location":'),
    ToolCallArgumentsDelta(index=0, arguments=' "San'),
    ToolCallArgumentsDelta(index=0, arguments=" Francisc"),
    ToolCallArgumentsDelta(index=0, arguments="o,"),
    ToolCallArgumentsDelta(index=0, arguments=' CA"}'),
    UsageEvent(usage=Usage(prompt_tokens=472, completion_tokens=89)),
    FinishEvent(finish_reason="tool_calls"),
]

START = {"type": "message_start", "message": {"usage": {"input_tokens": 3, "output_tokens": 1}}}
STOP = {"type": "message_stop"}


def _collect(backend: Backend) -> list[StreamEvent]:
    async def run() -> list[StreamEvent]:
        return [event async for event in backend.stream(REQUEST)]

    return asyncio.run(run())


def _anthropic(handler: Callable[[httpx.Request], httpx.Response]) -> AnthropicBackend:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return AnthropicBackend(api_key=API_KEY, client=client)


def _sse(*events: object) -> bytes:
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()


def _replay(*events: object) -> AnthropicBackend:
    return _anthropic(lambda request: httpx.Response(200, content=_sse(*events)))


def _text(text: str) -> dict[str, Any]:
    delta = {"type": "text_delta", "text": text}
    return {"type": "content_block_delta", "index": 0, "delta": delta}


def _tool_start(index: int, tool_id: str) -> dict[str, Any]:
    block = {"type": "tool_use", "id": tool_id, "name": "get_weather", "input": {}}
    return {"type": "content_block_start", "index": index, "content_block": block}


def _tool_json(index: int, partial: str) -> dict[str, Any]:
    delta = {"type": "input_json_delta", "partial_json": partial}
    return {"type": "content_block_delta", "index": index, "delta": delta}


def _message_delta(stop_reason: str) -> dict[str, Any]:
    return {
        "type": "message_delta",
        "delta": {"stop_reason": stop_reason},
        "usage": {"output_tokens": 9},
    }


USAGE = UsageEvent(usage=Usage(prompt_tokens=3, completion_tokens=9))
# What START reports: message_start carries the input count and the first output count.
SEEN = UsageEvent(usage=Usage(prompt_tokens=3, completion_tokens=1))


# --- fake backend ---


def test_fake_replays_scripted_events_in_order() -> None:
    assert _collect(FakeBackend(streams=[FIXTURE_EVENTS])) == FIXTURE_EVENTS


def test_fake_plays_one_scripted_stream_per_call_then_raises() -> None:
    first: list[StreamEvent] = [TextDelta(text="a"), FinishEvent(finish_reason="stop")]
    second: list[StreamEvent] = [TextDelta(text="b"), FinishEvent(finish_reason="stop")]
    backend = FakeBackend(streams=[first, second])

    assert _collect(backend) == first
    assert _collect(backend) == second
    with pytest.raises(RuntimeError):
        _collect(backend)


def test_stream_without_finish_ends_with_an_error() -> None:
    events = _collect(FakeBackend(streams=[[TextDelta(text="cut")]]))

    assert events[0] == TextDelta(text="cut")
    assert isinstance(events[1], ErrorEvent)
    assert len(events) == 2


def test_empty_stream_is_an_error() -> None:
    events = _collect(FakeBackend(streams=[[]]))

    assert [type(event) for event in events] == [ErrorEvent]


def test_usage_after_finish_is_kept_and_finish_stays_last() -> None:
    finish = FinishEvent(finish_reason="stop")

    events = _collect(FakeBackend(streams=[[TextDelta(text="a"), finish, USAGE]]))

    assert events == [TextDelta(text="a"), USAGE, finish]


def test_nothing_follows_an_error_event() -> None:
    error = ErrorEvent(message="boom")

    events = _collect(FakeBackend(streams=[[error, FinishEvent(finish_reason="stop")]]))

    assert events == [error]


# --- Anthropic adapter ---


def test_anthropic_fixture_maps_to_the_same_events_as_the_fake() -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, content=FIXTURE.read_bytes())

    events = _collect(_anthropic(handler))

    assert events == FIXTURE_EVENTS
    assert events == _collect(FakeBackend(streams=[FIXTURE_EVENTS]))
    assert json.loads(sent[0].content)["stream"] is True
    assert sent[0].headers["x-api-key"] == API_KEY


def test_anthropic_interleaved_tool_calls_keep_their_own_indices() -> None:
    backend = _replay(
        START,
        _text("Checking."),
        _tool_start(1, "toolu_a"),
        _tool_start(2, "toolu_b"),
        _tool_json(1, '{"city":'),
        _tool_json(2, '{"city": "Paris"'),
        _tool_json(1, ' "Ottawa"}'),
        _tool_json(2, "}"),
        _message_delta("tool_use"),
        STOP,
    )

    assert _collect(backend) == [
        SEEN,
        TextDelta(text="Checking."),
        ToolCallStart(index=0, id="toolu_a", name="get_weather"),
        ToolCallStart(index=1, id="toolu_b", name="get_weather"),
        ToolCallArgumentsDelta(index=0, arguments='{"city":'),
        ToolCallArgumentsDelta(index=1, arguments='{"city": "Paris"'),
        ToolCallArgumentsDelta(index=0, arguments=' "Ottawa"}'),
        ToolCallArgumentsDelta(index=1, arguments="}"),
        USAGE,
        FinishEvent(finish_reason="tool_calls"),
    ]


def test_anthropic_tool_call_without_arguments_gets_an_empty_object() -> None:
    backend = _replay(
        START, _tool_start(0, "toolu_a"), _tool_json(0, ""), _message_delta("tool_use"), STOP
    )

    assert _collect(backend) == [
        SEEN,
        ToolCallStart(index=0, id="toolu_a", name="get_weather"),
        USAGE,
        ToolCallArgumentsDelta(index=0, arguments="{}"),
        FinishEvent(finish_reason="tool_calls"),
    ]


@pytest.mark.parametrize(
    ("stop_reason", "finish", "empty_object"),
    [
        ("tool_use", "tool_calls", True),
        # A cut-off or unfinished call must not look complete, so it streams no arguments.
        ("end_turn", "stop", False),
        ("max_tokens", "length", False),
    ],
)
def test_anthropic_tool_call_without_arguments_gets_an_empty_object_only_on_a_tool_call_finish(
    stop_reason: str, finish: Literal["stop", "length", "tool_calls"], empty_object: bool
) -> None:
    backend = _replay(
        START, _tool_start(0, "toolu_a"), _tool_json(0, ""), _message_delta(stop_reason), STOP
    )
    expected: list[StreamEvent] = [
        SEEN,
        ToolCallStart(index=0, id="toolu_a", name="get_weather"),
        USAGE,
    ]
    if empty_object:
        expected.append(ToolCallArgumentsDelta(index=0, arguments="{}"))

    assert _collect(backend) == [*expected, FinishEvent(finish_reason=finish)]


def test_anthropic_unknown_events_and_thinking_are_ignored() -> None:
    thinking = {"type": "thinking_delta", "thinking": "hmm"}
    backend = _replay(
        START,
        {"type": "ping"},
        {"type": "something_new", "x": 1},
        {"type": "content_block_delta", "index": 0, "delta": thinking},
        _text("hi"),
        _message_delta("end_turn"),
        STOP,
    )

    assert _collect(backend) == [
        SEEN,
        TextDelta(text="hi"),
        USAGE,
        FinishEvent(finish_reason="stop"),
    ]


@pytest.mark.parametrize("events", [[], [START, _text("cut")], [_message_delta("end_turn")]])
def test_anthropic_stream_cut_before_message_stop_ends_with_an_error(events: list[object]) -> None:
    collected = _collect(_replay(*events))

    assert isinstance(collected[-1], ErrorEvent)
    assert not any(isinstance(event, FinishEvent) for event in collected)


def test_anthropic_error_event_ends_the_stream_and_is_only_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    error = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}

    with caplog.at_level("WARNING", logger="agentgate.backends.anthropic"):
        events = _collect(_replay(START, _text("a"), error, _text("b"), STOP))

    # The usage seen at message_start comes first (ADR 0006); the error ends the stream.
    assert events[:2] == [SEEN, TextDelta(text="a")]
    assert isinstance(events[2], ErrorEvent)
    assert len(events) == 3
    assert "Overloaded" not in events[2].message
    assert "overloaded_error: Overloaded" in caplog.text


@pytest.mark.parametrize(
    "body",
    [
        b"data: {not json\n\n",
        b"data: [1]\n\n",
        _sse({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta"}}),
        _sse(
            {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use"}},
        ),
    ],
)
def test_anthropic_malformed_event_becomes_an_error_event(body: bytes) -> None:
    events = _collect(
        _anthropic(lambda request: httpx.Response(200, content=_sse(START) + body + _sse(STOP)))
    )

    assert [type(event) for event in events] == [UsageEvent, ErrorEvent]


def test_anthropic_malformed_token_count_becomes_an_error_event() -> None:
    bad_start = {
        "type": "message_start",
        "message": {"usage": {"input_tokens": "x", "output_tokens": 1}},
    }

    events = _collect(
        _anthropic(lambda request: httpx.Response(200, content=_sse(bad_start) + _sse(STOP)))
    )

    assert [type(event) for event in events] == [ErrorEvent]


def test_anthropic_event_split_across_chunks_with_unicode_line_breaks_is_kept_whole() -> None:
    # JSON allows U+2028 and U+0085 unescaped, and str.splitlines() would cut the event there.
    text = "caf\u00e9\u2028next\u0085line"
    data = json.dumps(_text(text), ensure_ascii=False).encode()
    body = _sse(START) + b"data: " + data + b"\r\n\r\n" + _sse(_message_delta("end_turn"), STOP)

    async def one_byte_at_a_time() -> AsyncIterator[bytes]:
        for i in range(len(body)):
            yield body[i : i + 1]

    events = _collect(_anthropic(lambda request: httpx.Response(200, content=one_byte_at_a_time())))

    assert events == [SEEN, TextDelta(text=text), USAGE, FinishEvent(finish_reason="stop")]


class _Upstream(httpx.AsyncByteStream):
    """Sends one text delta, then drops the connection. Records whether it was closed."""

    closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield _sse(START, _text("a"))
        raise httpx.ReadError("connection reset")

    async def aclose(self) -> None:
        self.closed = True


def test_anthropic_connection_lost_mid_stream_becomes_an_error_event() -> None:
    events = _collect(_anthropic(lambda request: httpx.Response(200, stream=_Upstream())))

    assert events[:2] == [SEEN, TextDelta(text="a")]
    assert isinstance(events[2], ErrorEvent)
    assert len(events) == 3


def test_closing_the_stream_closes_the_upstream_response() -> None:
    upstream = _Upstream()

    async def run() -> None:
        stream = _anthropic(lambda request: httpx.Response(200, stream=upstream)).stream(REQUEST)
        assert await anext(stream) == SEEN
        assert await anext(stream) == TextDelta(text="a")
        assert not upstream.closed
        await stream.aclose()
        assert upstream.closed

    asyncio.run(run())


def test_anthropic_error_status_raises_before_any_event(caplog: pytest.LogCaptureFixture) -> None:
    body = {"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}}

    with caplog.at_level("WARNING", logger="agentgate.backends.anthropic"):
        with pytest.raises(BackendError) as excinfo:
            _collect(_anthropic(lambda request: httpx.Response(429, json=body)))

    assert excinfo.value.status_code == 429
    assert "slow down" not in str(excinfo.value)
    assert "rate_limit_error: slow down" in caplog.text


def test_anthropic_connect_failure_raises_before_any_event() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(BackendError):
        _collect(_anthropic(handler))


@pytest.mark.parametrize(
    ("stop_reason", "finish"),
    [
        ("refusal", "content_filter"),
        ("model_context_window_exceeded", "length"),
        ("server_timeout", "length"),
        ("pause_turn", None),
        ("schema_enforcement_failed", None),
    ],
)
def test_anthropic_stream_maps_each_documented_stop_reason(
    stop_reason: str, finish: Literal["stop", "length", "tool_calls", "content_filter"] | None
) -> None:
    backend = _replay(START, _message_delta(stop_reason), STOP)

    assert _collect(backend) == [SEEN, USAGE, FinishEvent(finish_reason=finish)]


def test_anthropic_refused_tool_call_gets_no_empty_object() -> None:
    backend = _replay(START, _tool_start(0, "toolu_a"), _message_delta("refusal"), STOP)

    assert _collect(backend) == [
        SEEN,
        ToolCallStart(index=0, id="toolu_a", name="get_weather"),
        USAGE,
        FinishEvent(finish_reason="content_filter"),
    ]



def _block_stop(index: int) -> dict[str, Any]:
    return {"type": "content_block_stop", "index": index}


def test_anthropic_empty_call_before_a_later_cut_gets_no_empty_object() -> None:
    # Option B: {} only when the reply finishes on tool_calls, so an earlier call gets none either.
    backend = _replay(
        START,
        _tool_start(0, "toolu_a"),
        _block_stop(0),
        _tool_start(1, "toolu_b"),
        _message_delta("max_tokens"),
        STOP,
    )

    assert _collect(backend) == [
        SEEN,
        ToolCallStart(index=0, id="toolu_a", name="get_weather"),
        ToolCallStart(index=1, id="toolu_b", name="get_weather"),
        USAGE,
        FinishEvent(finish_reason="length"),
    ]


def test_anthropic_two_empty_calls_cut_by_length_match_complete() -> None:
    # The same reply through stream() and complete() gives the same arguments: none for both.
    backend = _replay(
        START,
        _tool_start(0, "toolu_a"),
        _block_stop(0),
        _tool_start(1, "toolu_b"),
        _block_stop(1),
        _message_delta("max_tokens"),
        STOP,
    )

    events = _collect(backend)

    assert [e for e in events if isinstance(e, ToolCallArgumentsDelta)] == []
    assert events[-1] == FinishEvent(finish_reason="length")


def test_anthropic_call_cut_before_its_block_stops_is_not_completed() -> None:
    backend = _replay(START, _tool_start(0, "toolu_a"), _message_delta("max_tokens"), STOP)

    assert _collect(backend) == [
        SEEN,
        ToolCallStart(index=0, id="toolu_a", name="get_weather"),
        USAGE,
        FinishEvent(finish_reason="length"),
    ]


def test_anthropic_cut_call_with_partial_arguments_keeps_them_and_gets_no_empty_object() -> None:
    backend = _replay(
        START,
        _tool_start(0, "toolu_a"),
        _tool_json(0, '{"text": "The oc'),
        _message_delta("max_tokens"),
        STOP,
    )

    assert _collect(backend) == [
        SEEN,
        ToolCallStart(index=0, id="toolu_a", name="get_weather"),
        ToolCallArgumentsDelta(index=0, arguments='{"text": "The oc'),
        USAGE,
        FinishEvent(finish_reason="length"),
    ]


def test_anthropic_block_stop_alone_does_not_complete_a_call_cut_by_length() -> None:
    # The stop comes, but no later block starts, so nothing says this call is done.
    backend = _replay(
        START, _tool_start(0, "toolu_a"), _block_stop(0), _message_delta("max_tokens"), STOP
    )

    assert _collect(backend) == [
        SEEN,
        ToolCallStart(index=0, id="toolu_a", name="get_weather"),
        USAGE,
        FinishEvent(finish_reason="length"),
    ]


def test_anthropic_block_stop_then_end_turn_gets_no_empty_object() -> None:
    backend = _replay(
        START, _tool_start(0, "toolu_a"), _block_stop(0), _message_delta("end_turn"), STOP
    )

    assert _collect(backend) == [
        SEEN,
        ToolCallStart(index=0, id="toolu_a", name="get_weather"),
        USAGE,
        FinishEvent(finish_reason="stop"),
    ]
