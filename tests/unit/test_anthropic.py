"""Specs for the Anthropic adapter. Run: uv run pytest tests/unit/test_anthropic.py -q

The HTTP layer is replaced with httpx.MockTransport. No network calls happen.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest

from agentgate.backends.anthropic import AnthropicBackend
from agentgate.core.errors import BackendError
from agentgate.core.types import (
    Message,
    Request,
    Response,
    TextPart,
    ToolCallPart,
    ToolDefinition,
    ToolResultPart,
)

API_KEY = "sk-test-secret-key"


def _reply(text: str = "hello") -> dict[str, object]:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-test",
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 3, "output_tokens": 2},
    }


def _backend(handler: Callable[[httpx.Request], httpx.Response]) -> AnthropicBackend:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return AnthropicBackend(api_key=API_KEY, client=client)


def _user(text: str) -> Message:
    return Message(role="user", parts=[TextPart(text=text)])


def _request(*messages: Message, max_tokens: int | None = None) -> Request:
    return Request(model="claude-test", messages=list(messages), max_tokens=max_tokens)


def test_complete_returns_text_and_usage() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_reply("hello"))

    backend = _backend(handler)
    result = asyncio.run(backend.complete(_request(_user("hi"))))

    assert isinstance(result, Response)
    assert result.message.parts == [TextPart(text="hello")]
    assert result.usage.prompt_tokens == 3
    assert result.usage.completion_tokens == 2


def test_system_message_moves_to_top_level_field() -> None:
    sent: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        sent.update(json.loads(request.content))
        return httpx.Response(200, json=_reply())

    backend = _backend(handler)
    asyncio.run(
        backend.complete(
            _request(
                Message(role="system", parts=[TextPart(text="be brief")]),
                _user("hi"),
            )
        )
    )

    assert sent["system"] == "be brief"
    assert sent["messages"] == [{"role": "user", "content": "hi"}]


def test_missing_max_tokens_sends_default() -> None:
    sent: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        sent.update(json.loads(request.content))
        return httpx.Response(200, json=_reply())

    backend = _backend(handler)
    asyncio.run(backend.complete(_request(_user("hi"))))

    assert sent["max_tokens"] == 1024


def test_stop_sequences_are_sent() -> None:
    sent: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        sent.update(json.loads(request.content))
        return httpx.Response(200, json=_reply())

    backend = _backend(handler)
    request = Request(model="claude-test", messages=[_user("hi")], stop=["END"])
    asyncio.run(backend.complete(request))

    assert sent["stop_sequences"] == ["END"]


def test_non_2xx_becomes_backend_error_without_leaking_details() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text=f"upstream said {API_KEY}")

    backend = _backend(handler)

    with pytest.raises(BackendError) as excinfo:
        asyncio.run(backend.complete(_request(_user("hi"))))

    assert excinfo.value.status_code == 500
    assert API_KEY not in str(excinfo.value)
    assert "upstream said" not in str(excinfo.value)


def test_upstream_error_detail_is_logged_but_not_raised(caplog: pytest.LogCaptureFixture) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "type": "error",
                "error": {
                    "type": "invalid_request_error",
                    "message": "Your credit balance is too low",
                },
            },
        )

    backend = _backend(handler)

    with caplog.at_level("WARNING", logger="agentgate.backends.anthropic"):
        with pytest.raises(BackendError) as excinfo:
            asyncio.run(backend.complete(_request(_user("hi"))))

    assert "invalid_request_error" in caplog.text
    assert "credit balance is too low" in caplog.text
    assert "credit balance" not in str(excinfo.value)
    assert API_KEY not in caplog.text


def test_timeout_becomes_backend_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("timed out")

    backend = _backend(handler)

    with pytest.raises(BackendError):
        asyncio.run(backend.complete(_request(_user("hi"))))


def test_malformed_reply_becomes_backend_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"unexpected": True})

    backend = _backend(handler)

    with pytest.raises(BackendError):
        asyncio.run(backend.complete(_request(_user("hi"))))


class _Unreadable(httpx.AsyncByteStream):
    """Sends the given pieces, then fails to decode the body, as httpx does on a bad gzip stream."""

    def __init__(self, *pieces: bytes) -> None:
        self._pieces = pieces

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for piece in self._pieces:
            yield piece
        raise httpx.DecodingError("could not decode the body")


def test_undecodable_reply_becomes_backend_error_with_no_status() -> None:
    backend = _backend(lambda request: httpx.Response(200, stream=_Unreadable()))

    with pytest.raises(BackendError) as excinfo:
        asyncio.run(backend.complete(_request(_user("hi"))))

    assert excinfo.value.status_code is None


def test_reply_cut_off_mid_body_becomes_backend_error() -> None:
    cut = b'{"id": "msg_1", "content": [{"type": "text", "te'
    backend = _backend(lambda request: httpx.Response(200, stream=_Unreadable(cut)))

    with pytest.raises(BackendError):
        asyncio.run(backend.complete(_request(_user("hi"))))


def test_tools_and_tool_history_are_sent_as_anthropic_blocks() -> None:
    sent: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=_reply())

    backend = _backend(handler)
    request = Request(
        model="claude-test",
        tools=[
            ToolDefinition(
                name="get_weather",
                description="Weather for a city",
                parameters={"type": "object", "properties": {"city": {"type": "string"}}},
            )
        ],
        messages=[
            _user("Weather in Ottawa?"),
            Message(
                role="assistant",
                parts=[
                    ToolCallPart(id="toolu_1", name="get_weather", arguments={"city": "Ottawa"})
                ],
            ),
            Message(role="tool", parts=[ToolResultPart(tool_call_id="toolu_1", content="18C")]),
        ],
    )

    asyncio.run(backend.complete(request))

    body = sent[0]
    assert body["tools"] == [
        {
            "name": "get_weather",
            "description": "Weather for a city",
            "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}},
        }
    ]
    messages = body["messages"]
    assert messages[1] == {
        "role": "assistant",
        "content": [
            {
                "type": "tool_use",
                "id": "toolu_1",
                "name": "get_weather",
                "input": {"city": "Ottawa"},
            }
        ],
    }
    assert messages[2] == {
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "18C"}],
    }


def test_tool_use_reply_becomes_a_tool_call_with_finish_reason() -> None:
    reply = {
        "id": "msg_2",
        "content": [
            {"type": "text", "text": ""},
            {
                "type": "tool_use",
                "id": "toolu_9",
                "name": "get_weather",
                "input": {"city": "Ottawa"},
            },
        ],
        "stop_reason": "tool_use",
        "usage": {"input_tokens": 5, "output_tokens": 7},
    }

    backend = _backend(lambda request: httpx.Response(200, json=reply))
    result = asyncio.run(backend.complete(_request(_user("weather?"))))

    assert result.finish_reason == "tool_calls"
    assert result.message.parts == [
        TextPart(text=""),
        ToolCallPart(id="toolu_9", name="get_weather", arguments={"city": "Ottawa"}),
    ]


@pytest.mark.parametrize(
    ("stop_reason", "finish"),
    [
        ("refusal", "content_filter"),
        ("model_context_window_exceeded", "length"),
        ("server_timeout", "length"),
        # Documented as unmapped: pause_turn asks the client to resend, and a schema failure
        # discards the reply. Neither has a core finish reason.
        ("pause_turn", None),
        ("schema_enforcement_failed", None),
    ],
)
def test_complete_maps_each_documented_stop_reason(stop_reason: str, finish: str | None) -> None:
    reply = _reply() | {"stop_reason": stop_reason}

    backend = _backend(lambda request: httpx.Response(200, json=reply))
    result = asyncio.run(backend.complete(_request(_user("hi"))))

    assert result.finish_reason == finish


def test_complete_two_empty_calls_cut_by_length_get_no_arguments() -> None:
    reply = {
        "id": "msg_4",
        "content": [
            {"type": "tool_use", "id": "toolu_a", "name": "get_time", "input": {}},
            {"type": "tool_use", "id": "toolu_b", "name": "get_time", "input": {}},
        ],
        "stop_reason": "max_tokens",
        "usage": {"input_tokens": 3, "output_tokens": 2},
    }

    result = asyncio.run(_backend(lambda request: httpx.Response(200, json=reply)).complete(
        _request(_user("time?"))
    ))

    calls = [part for part in result.message.parts if isinstance(part, ToolCallPart)]
    assert [call.arguments for call in calls] == [None, None]


@pytest.mark.parametrize(
    ("stop_reason", "arguments"),
    [("tool_use", {}), ("max_tokens", None), ("end_turn", None)],
)
def test_complete_tool_call_with_empty_input_is_complete_only_on_tool_use(
    stop_reason: str, arguments: dict[str, object] | None
) -> None:
    reply = {
        "id": "msg_3",
        "content": [{"type": "tool_use", "id": "toolu_1", "name": "get_time", "input": {}}],
        "stop_reason": stop_reason,
        "usage": {"input_tokens": 3, "output_tokens": 2},
    }

    backend = _backend(lambda request: httpx.Response(200, json=reply))
    result = asyncio.run(backend.complete(_request(_user("time?"))))

    calls = [part for part in result.message.parts if isinstance(part, ToolCallPart)]
    assert calls[0].arguments == arguments


def test_cut_off_call_in_history_is_sent_upstream_with_empty_input() -> None:
    sent: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        sent.update(json.loads(request.content))
        return httpx.Response(200, json=_reply())

    history = [
        Message(
            role="assistant",
            parts=[ToolCallPart(id="toolu_1", name="get_time", arguments=None)],
        ),
        _user("go on"),
    ]
    asyncio.run(_backend(handler).complete(_request(*history)))

    assert sent["messages"][0]["content"][0]["input"] == {}
