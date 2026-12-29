"""Specs for the OpenAI-compatible adapter.

The HTTP layer is httpx.MockTransport, so no network calls.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from typing import Any, Literal

import httpx
import pytest

from agentgate.backends.openai_compat import OpenAICompatBackend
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
from agentgate.core.types import (
    Message,
    Request,
    TextPart,
    ToolCallPart,
    ToolDefinition,
    ToolResultPart,
    Usage,
)

BASE_URL = "http://localhost:11434/v1"
DONE = b"data: [DONE]\n\n"


def _backend(
    handler: Callable[[httpx.Request], httpx.Response], api_key: str | None = None
) -> OpenAICompatBackend:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return OpenAICompatBackend(base_url=BASE_URL, api_key=api_key, client=client)


def _reply(message: dict[str, Any], finish: str = "stop") -> dict[str, Any]:
    return {
        "id": "chatcmpl-1",
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13},
    }


def _user(text: str) -> Message:
    return Message(role="user", parts=[TextPart(text=text)])


def test_name_identifies_the_adapter() -> None:
    assert OpenAICompatBackend(base_url=BASE_URL).name == "openai_compat"


def test_request_goes_to_chat_completions_with_tools_and_no_auth_header() -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=_reply({"role": "assistant", "content": "hi"}))

    request = Request(
        model="llama3.1",
        messages=[_user("weather?")],
        tools=[
            ToolDefinition(
                name="get_weather",
                description="Weather for a city",
                parameters={"type": "object", "properties": {"city": {"type": "string"}}},
            )
        ],
    )
    asyncio.run(_backend(handler).complete(request))

    assert str(sent[0].url) == f"{BASE_URL}/chat/completions"
    assert "authorization" not in sent[0].headers
    body = json.loads(sent[0].content)
    assert body["model"] == "llama3.1"
    assert body["tools"] == [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "description": "Weather for a city",
                "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
            },
        }
    ]


def test_bearer_key_is_sent_when_configured() -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=_reply({"role": "assistant", "content": "hi"}))

    asyncio.run(
        _backend(handler, api_key="sk-test").complete(Request(model="m", messages=[_user("hi")]))
    )

    assert sent[0].headers["authorization"] == "Bearer sk-test"


def test_tool_call_reply_maps_to_core_with_usage_and_finish_reason() -> None:
    reply = _reply(
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": '{"city": "Ottawa"}'},
                }
            ],
        },
        finish="tool_calls",
    )

    result = asyncio.run(
        _backend(lambda request: httpx.Response(200, json=reply)).complete(
            Request(model="m", messages=[_user("weather?")])
        )
    )

    assert result.finish_reason == "tool_calls"
    assert result.usage.prompt_tokens == 9
    assert result.usage.completion_tokens == 4
    assert result.message.parts == [
        TextPart(text=""),
        ToolCallPart(id="call_1", name="get_weather", arguments={"city": "Ottawa"}),
    ]


def test_tool_history_is_sent_in_openai_wire_format() -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=_reply({"role": "assistant", "content": "18C"}))

    history = [
        _user("weather?"),
        Message(
            role="assistant",
            parts=[ToolCallPart(id="call_1", name="get_weather", arguments={"city": "Ottawa"})],
        ),
        Message(role="tool", parts=[ToolResultPart(tool_call_id="call_1", content="18C")]),
    ]
    asyncio.run(_backend(handler).complete(Request(model="m", messages=history)))

    messages = json.loads(sent[0].content)["messages"]
    assert messages[1] == {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "get_weather", "arguments": '{"city": "Ottawa"}'},
            }
        ],
    }
    assert messages[2] == {"role": "tool", "tool_call_id": "call_1", "content": "18C"}


def test_upstream_error_status_raises_with_that_status() -> None:
    backend = _backend(lambda request: httpx.Response(429, json={"error": "slow down"}))

    with pytest.raises(BackendError) as excinfo:
        asyncio.run(backend.complete(Request(model="m", messages=[_user("hi")])))

    assert excinfo.value.status_code == 429


def test_transport_failure_raises_backend_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(BackendError):
        asyncio.run(_backend(handler).complete(Request(model="m", messages=[_user("hi")])))


@pytest.mark.parametrize(
    "reply",
    [
        {"usage": {"prompt_tokens": 1, "completion_tokens": 1}},
        {"choices": [], "usage": {"prompt_tokens": 1, "completion_tokens": 1}},
        _reply({"role": "assistant", "content": ["not", "text"]}),
    ],
)
def test_malformed_reply_raises_backend_error(reply: dict[str, Any]) -> None:
    backend = _backend(lambda request: httpx.Response(200, json=reply))

    with pytest.raises(BackendError):
        asyncio.run(backend.complete(Request(model="m", messages=[_user("hi")])))


class _Unreadable(httpx.AsyncByteStream):
    """Sends the given pieces, then fails to decode the body, as httpx does on a bad gzip stream."""

    def __init__(self, *pieces: bytes) -> None:
        self._pieces = pieces

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for piece in self._pieces:
            yield piece
        raise httpx.DecodingError("could not decode the body")


def test_undecodable_reply_raises_backend_error_with_no_status() -> None:
    backend = _backend(lambda request: httpx.Response(200, stream=_Unreadable()))

    with pytest.raises(BackendError) as excinfo:
        asyncio.run(backend.complete(Request(model="m", messages=[_user("hi")])))

    assert excinfo.value.status_code is None


def test_reply_cut_off_mid_body_raises_backend_error() -> None:
    cut = b'{"id": "chatcmpl-1", "choices": [{"index": 0, "message": {"role": "assi'
    backend = _backend(lambda request: httpx.Response(200, stream=_Unreadable(cut)))

    with pytest.raises(BackendError):
        asyncio.run(backend.complete(Request(model="m", messages=[_user("hi")])))


# --- stream ---


def _collect(backend: OpenAICompatBackend) -> list[StreamEvent]:
    async def run() -> list[StreamEvent]:
        return [event async for event in backend.stream(_STREAM_REQUEST)]

    return asyncio.run(run())


_STREAM_REQUEST = Request(model="llama3.1", messages=[_user("hi")])


def _sse(*chunks: object) -> bytes:
    return "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks).encode()


def _chunk(delta: dict[str, Any] | None = None, finish: str | None = None) -> dict[str, Any]:
    # OpenAI sends "usage": null on every chunk when usage is requested.
    choice = {"index": 0, "delta": delta or {}, "finish_reason": finish}
    return {"id": "chatcmpl-1", "choices": [choice], "usage": None}


def _usage_chunk(prompt: int, completion: int) -> dict[str, Any]:
    usage = {"prompt_tokens": prompt, "completion_tokens": completion}
    return {"id": "chatcmpl-1", "choices": [], "usage": usage}


def _stream_reply(body: bytes) -> Callable[[httpx.Request], httpx.Response]:
    return lambda request: httpx.Response(200, content=body)


def test_stream_text_chunks_become_text_deltas_then_finish() -> None:
    body = _sse(
        _chunk({"role": "assistant", "content": ""}),
        _chunk({"content": "Hel"}),
        _chunk({"content": "lo"}),
        _chunk({}, finish="stop"),
    )

    events = _collect(_backend(_stream_reply(body + DONE)))

    assert events == [
        TextDelta(text="Hel"),
        TextDelta(text="lo"),
        FinishEvent(finish_reason="stop"),
    ]


def test_streamed_tool_call_with_arguments_in_pieces_is_indexed() -> None:
    start = {"index": 0, "id": "call_1", "type": "function", "function": {"name": "get_weather"}}
    body = _sse(
        _chunk({"tool_calls": [start]}),
        _chunk({"tool_calls": [{"index": 0, "function": {"arguments": '{"city":'}}]}),
        _chunk({"tool_calls": [{"index": 0, "function": {"arguments": ' "Ottawa"}'}}]}),
        _chunk({}, finish="tool_calls"),
    )

    events = _collect(_backend(_stream_reply(body + DONE)))

    assert events == [
        ToolCallStart(index=0, id="call_1", name="get_weather"),
        ToolCallArgumentsDelta(index=0, arguments='{"city":'),
        ToolCallArgumentsDelta(index=0, arguments=' "Ottawa"}'),
        FinishEvent(finish_reason="tool_calls"),
    ]


def test_parallel_streamed_tool_calls_keep_their_own_indexes() -> None:
    body = _sse(
        _chunk({"tool_calls": [{"index": 0, "id": "call_a", "function": {"name": "a"}}]}),
        _chunk({"tool_calls": [{"index": 1, "id": "call_b", "function": {"name": "b"}}]}),
        _chunk({"tool_calls": [{"index": 1, "function": {"arguments": "{}"}}]}),
        _chunk({"tool_calls": [{"index": 0, "function": {"arguments": "{}"}}]}),
        _chunk({}, finish="tool_calls"),
    )

    events = _collect(_backend(_stream_reply(body + DONE)))

    assert events == [
        ToolCallStart(index=0, id="call_a", name="a"),
        ToolCallStart(index=1, id="call_b", name="b"),
        ToolCallArgumentsDelta(index=1, arguments="{}"),
        ToolCallArgumentsDelta(index=0, arguments="{}"),
        FinishEvent(finish_reason="tool_calls"),
    ]


@pytest.mark.parametrize(
    ("finish", "empty_object"),
    [("tool_calls", True), ("stop", False), ("length", False)],
)
@pytest.mark.parametrize(
    "function",
    [
        {"name": "get_time", "arguments": ""},
        {"name": "get_time"},
    ],
    ids=["empty_string", "omitted"],
)
def test_streamed_tool_call_with_no_parameters_gets_an_empty_object_only_on_a_tool_call_finish(
    function: dict[str, Any],
    finish: Literal["stop", "length", "tool_calls"],
    empty_object: bool,
) -> None:
    start = {"index": 0, "id": "call_1", "type": "function", "function": function}
    body = _sse(_chunk({"tool_calls": [start]}), _chunk({}, finish=finish)) + DONE

    events = _collect(_backend(_stream_reply(body)))

    expected: list[StreamEvent] = [ToolCallStart(index=0, id="call_1", name="get_time")]
    if empty_object:
        expected.append(ToolCallArgumentsDelta(index=0, arguments="{}"))
    assert events == [*expected, FinishEvent(finish_reason=finish)]


def test_streamed_tool_call_with_arguments_in_pieces_and_empty_last_piece_is_unchanged() -> None:
    start = {"index": 0, "id": "call_1", "type": "function", "function": {"name": "get_weather"}}
    body = _sse(
        _chunk({"tool_calls": [start]}),
        _chunk({"tool_calls": [{"index": 0, "function": {"arguments": '{"city":'}}]}),
        _chunk({"tool_calls": [{"index": 0, "function": {"arguments": ' "Ottawa"}'}}]}),
        _chunk({"tool_calls": [{"index": 0, "function": {"arguments": ""}}]}),
        _chunk({}, finish="stop"),
    )

    events = _collect(_backend(_stream_reply(body + DONE)))

    assert events == [
        ToolCallStart(index=0, id="call_1", name="get_weather"),
        ToolCallArgumentsDelta(index=0, arguments='{"city":'),
        ToolCallArgumentsDelta(index=0, arguments=' "Ottawa"}'),
        FinishEvent(finish_reason="stop"),
    ]


def test_one_call_with_arguments_and_one_without_each_get_their_own_result() -> None:
    body = _sse(
        _chunk({"tool_calls": [{"index": 0, "id": "call_a", "function": {"name": "a"}}]}),
        _chunk({"tool_calls": [{"index": 0, "function": {"arguments": '{"x": 1}'}}]}),
        _chunk({"tool_calls": [{"index": 1, "id": "call_b", "function": {"name": "b"}}]}),
        _chunk({}, finish="tool_calls"),
    ) + DONE

    events = _collect(_backend(_stream_reply(body)))

    assert events == [
        ToolCallStart(index=0, id="call_a", name="a"),
        ToolCallArgumentsDelta(index=0, arguments='{"x": 1}'),
        ToolCallStart(index=1, id="call_b", name="b"),
        ToolCallArgumentsDelta(index=1, arguments="{}"),
        FinishEvent(finish_reason="tool_calls"),
    ]


def test_usage_in_last_chunk_comes_before_finish() -> None:
    body = _sse(_chunk({"content": "hi"}), _chunk({}, finish="stop"), _usage_chunk(9, 4))

    events = _collect(_backend(_stream_reply(body + DONE)))

    assert events == [
        TextDelta(text="hi"),
        UsageEvent(usage=Usage(prompt_tokens=9, completion_tokens=4)),
        FinishEvent(finish_reason="stop"),
    ]


def test_no_usage_from_upstream_means_no_usage_event_and_finish_is_last() -> None:
    body = _sse(_chunk({"content": "hi"}), _chunk({}, finish="stop"))

    events = _collect(_backend(_stream_reply(body + DONE)))

    assert events == [TextDelta(text="hi"), FinishEvent(finish_reason="stop")]


def test_done_marker_ends_the_stream_cleanly_after_finish() -> None:
    body = _sse(_chunk({}, finish="length")) + DONE + _sse(_chunk({"content": "late"}))

    events = _collect(_backend(_stream_reply(body)))

    assert events == [FinishEvent(finish_reason="length")]


def test_stream_without_done_marker_still_ends_cleanly_after_finish() -> None:
    body = _sse(_chunk({"content": "hi"}), _chunk({}, finish="stop"))

    events = _collect(_backend(_stream_reply(body)))

    assert events == [TextDelta(text="hi"), FinishEvent(finish_reason="stop")]


def test_unmapped_finish_reason_becomes_finish_with_no_reason() -> None:
    body = _sse(_chunk({}, finish="something_new")) + DONE

    assert _collect(_backend(_stream_reply(body))) == [FinishEvent(finish_reason=None)]


@pytest.mark.parametrize(
    "error_chunk",
    [
        {
            "id": "chatcmpl-1",
            "error": {"message": "Provider disconnected", "code": 502},
            "choices": [{"index": 0, "delta": {}, "finish_reason": "error"}],
        },
        _chunk({}, finish="error"),
    ],
)
def test_upstream_error_chunk_becomes_an_error_event_not_a_finish(
    error_chunk: dict[str, Any],
) -> None:
    body = _sse(_chunk({"content": "cut"}), error_chunk, _chunk({}, finish="stop")) + DONE

    events = _collect(_backend(_stream_reply(body)))

    assert events[0] == TextDelta(text="cut")
    assert isinstance(events[-1], ErrorEvent)
    assert "Provider disconnected" not in events[-1].message
    assert not any(isinstance(event, FinishEvent) for event in events)


def test_upstream_closing_without_finish_reason_is_an_error() -> None:
    body = _sse(_chunk({"content": "cut"}), _usage_chunk(9, 4))

    events = _collect(_backend(_stream_reply(body)))

    assert events[0] == TextDelta(text="cut")
    assert isinstance(events[-1], ErrorEvent)
    assert not any(isinstance(event, FinishEvent) for event in events)


def test_upstream_429_before_streaming_raises_on_first_event() -> None:
    backend = _backend(lambda request: httpx.Response(429, json={"error": "slow down"}))

    with pytest.raises(BackendError) as excinfo:
        _collect(backend)

    assert excinfo.value.status_code == 429
    assert "slow down" not in str(excinfo.value)


def test_connect_failure_before_streaming_raises_backend_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(BackendError):
        _collect(_backend(handler))


@pytest.mark.parametrize("status", [401, 429])
def test_error_status_survives_an_unreadable_error_body(status: int) -> None:
    upstream = _Upstream(then_fail=True)

    with pytest.raises(BackendError) as excinfo:
        _collect(_backend(lambda request: httpx.Response(status, stream=upstream)))

    assert excinfo.value.status_code == status


@pytest.mark.parametrize(
    "bad_chunk",
    [
        b"data: {not json\n\n",
        b"data: [1]\n\n",
        _sse({"choices": [{"index": 0}]}),
        _sse({"choices": [{"index": 0, "delta": {"content": 5}}]}),
    ],
)
def test_malformed_chunk_becomes_an_error_event(bad_chunk: bytes) -> None:
    body = _sse(_chunk({"content": "a"})) + bad_chunk + _sse(_chunk({}, finish="stop")) + DONE

    events = _collect(_backend(_stream_reply(body)))

    assert events[0] == TextDelta(text="a")
    assert [type(event) for event in events] == [TextDelta, ErrorEvent]


class _Upstream(httpx.AsyncByteStream):
    """Sends pieces in order and records whether the connection was closed."""

    def __init__(self, *pieces: bytes, then_fail: bool = False) -> None:
        self._pieces = pieces
        self._then_fail = then_fail
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for piece in self._pieces:
            yield piece
        if self._then_fail:
            raise httpx.ReadError("connection reset")

    async def aclose(self) -> None:
        self.closed = True


def test_connection_lost_mid_stream_becomes_an_error_event() -> None:
    upstream = _Upstream(_sse(_chunk({"content": "a"})), then_fail=True)

    events = _collect(_backend(lambda request: httpx.Response(200, stream=upstream)))

    assert events[0] == TextDelta(text="a")
    assert isinstance(events[1], ErrorEvent)
    assert len(events) == 2


def test_undecodable_stream_ends_with_error_event_and_keeps_usage_seen() -> None:
    body = _sse(_chunk({"content": "a"}), _usage_chunk(9, 4))
    backend = _backend(lambda request: httpx.Response(200, stream=_Unreadable(body)))

    events = _collect(backend)

    assert events == [
        TextDelta(text="a"),
        UsageEvent(usage=Usage(prompt_tokens=9, completion_tokens=4)),
        ErrorEvent(message="Upstream connection failed mid-stream"),
    ]


def test_closing_the_stream_closes_the_upstream_call() -> None:
    upstream = _Upstream(_sse(_chunk({"content": "a"})), _sse(_chunk({}, finish="stop")) + DONE)

    async def run() -> None:
        stream = _backend(lambda request: httpx.Response(200, stream=upstream)).stream(
            _STREAM_REQUEST
        )
        assert await anext(stream) == TextDelta(text="a")
        assert not upstream.closed
        await stream.aclose()
        assert upstream.closed

    asyncio.run(run())


def test_stream_request_asks_for_sse_and_usage() -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, content=_sse(_chunk({}, finish="stop")) + DONE)

    _collect(_backend(handler))

    body = json.loads(sent[0].content)
    assert str(sent[0].url) == f"{BASE_URL}/chat/completions"
    assert body["stream"] is True
    assert body["stream_options"] == {"include_usage": True}


def test_stream_sends_bearer_key_when_configured() -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, content=_sse(_chunk({}, finish="stop")) + DONE)

    _collect(_backend(handler, api_key="sk-test"))

    assert sent[0].headers["authorization"] == "Bearer sk-test"


def test_empty_key_sends_no_auth_header_for_ollama() -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, content=_sse(_chunk({}, finish="stop")) + DONE)

    _collect(_backend(handler, api_key=""))

    assert "authorization" not in sent[0].headers


@pytest.mark.parametrize(
    ("finish", "expected"),
    [("content_filter", "content_filter"), ("function_call", None)],
)
def test_stream_maps_blocked_and_legacy_finish_reasons(
    finish: str, expected: Literal["content_filter"] | None
) -> None:
    body = _sse(_chunk({}, finish=finish)) + DONE

    assert _collect(_backend(_stream_reply(body))) == [FinishEvent(finish_reason=expected)]


@pytest.mark.parametrize(
    ("finish", "expected"),
    [("content_filter", "content_filter"), ("function_call", None)],
)
def test_complete_maps_blocked_and_legacy_finish_reasons(finish: str, expected: str | None) -> None:
    reply = _reply({"role": "assistant", "content": "x"}, finish=finish)

    backend = _backend(lambda request: httpx.Response(200, json=reply))
    result = asyncio.run(backend.complete(Request(model="m", messages=[_user("hi")])))

    assert result.finish_reason == expected


def test_streamed_tool_call_ended_by_content_filter_gets_no_empty_object() -> None:
    start = {"index": 0, "id": "call_1", "type": "function", "function": {"name": "get_time"}}
    body = _sse(_chunk({"tool_calls": [start]}), _chunk({}, finish="content_filter")) + DONE

    assert _collect(_backend(_stream_reply(body))) == [
        ToolCallStart(index=0, id="call_1", name="get_time"),
        FinishEvent(finish_reason="content_filter"),
    ]



def test_last_call_with_no_arguments_cut_by_length_gets_no_empty_object() -> None:
    body = _sse(
        _chunk({"tool_calls": [{"index": 0, "id": "call_a", "function": {"name": "get_time"}}]}),
        _chunk({"tool_calls": [{"index": 0, "function": {"arguments": "{}"}}]}),
        _chunk({"tool_calls": [{"index": 1, "id": "call_b", "function": {"name": "get_weather"}}]}),
        _chunk({}, finish="length"),
    ) + DONE

    assert _collect(_backend(_stream_reply(body))) == [
        ToolCallStart(index=0, id="call_a", name="get_time"),
        ToolCallArgumentsDelta(index=0, arguments="{}"),
        ToolCallStart(index=1, id="call_b", name="get_weather"),
        FinishEvent(finish_reason="length"),
    ]


@pytest.mark.parametrize(
    ("finish", "arguments"),
    [("tool_calls", {}), ("stop", None), ("length", None), ("content_filter", None)],
)
def test_complete_tool_call_with_no_argument_text_is_complete_only_on_tool_calls(
    finish: str, arguments: dict[str, object] | None
) -> None:
    reply = _reply(
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "get_time"}}],
        },
        finish=finish,
    )

    result = asyncio.run(
        _backend(lambda request: httpx.Response(200, json=reply)).complete(
            Request(model="m", messages=[_user("time?")])
        )
    )

    calls = [part for part in result.message.parts if isinstance(part, ToolCallPart)]
    assert calls[0].arguments == arguments
    assert result.finish_reason == finish


def test_cut_off_call_in_history_is_sent_upstream_as_an_empty_object() -> None:
    sent: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        sent.update(json.loads(request.content))
        return httpx.Response(200, json=_reply({"role": "assistant", "content": "ok"}))

    history = [
        Message(
            role="assistant",
            parts=[ToolCallPart(id="call_1", name="get_time", arguments=None)],
        ),
        _user("go on"),
    ]
    asyncio.run(_backend(handler).complete(Request(model="m", messages=history)))

    assert sent["messages"][0]["tool_calls"][0]["function"]["arguments"] == "{}"


def test_complete_rejects_null_as_argument_text() -> None:
    # "null" is text that parses to None. It is not an absent argument, so the call is malformed.
    reply = _reply(
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "get_time", "arguments": "null"},
                }
            ],
        },
        finish="tool_calls",
    )

    with pytest.raises(BackendError):
        asyncio.run(
            _backend(lambda request: httpx.Response(200, json=reply)).complete(
                Request(model="m", messages=[_user("time?")])
            )
        )
