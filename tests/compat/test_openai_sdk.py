"""Compatibility: the real OpenAI Python SDK talks to the gateway in process.

Client code changes only base_url and api_key, which is the promise in ADR 0003.
The backend is scripted, so these tests make no network calls.
"""

from collections.abc import AsyncGenerator

import openai
import pytest
from fastapi.testclient import TestClient
from openai.types.chat import (
    ChatCompletionMessageFunctionToolCall,
    ChatCompletionMessageParam,
    ChatCompletionToolParam,
)

from agentgate.api.app import create_app
from agentgate.backends.fake import FakeBackend
from agentgate.config import Settings
from agentgate.core.errors import BackendError
from agentgate.core.stream import (
    ErrorEvent,
    FinishEvent,
    StreamEvent,
    TextDelta,
    ToolCallArgumentsDelta,
    ToolCallStart,
)
from agentgate.core.types import Message, Request, Response, TextPart, ToolCallPart, Usage
from agentgate.storage.ledger import InMemoryLedger

MODEL = "claude-haiku-5-5"
GATEWAY_KEY = "gw-test-key"
SETTINGS = Settings(
    commit_hash="abc1234",
    database_url="postgresql://unused",
    anthropic_api_key="k",
    gateway_api_key=GATEWAY_KEY,
)
MESSAGES: list[ChatCompletionMessageParam] = [{"role": "user", "content": "hi"}]


def _reply(text: str = "hello") -> Response:
    return Response(
        id="msg_1",
        model=MODEL,
        created=0,
        message=Message(role="assistant", parts=[TextPart(text=text)]),
        finish_reason="stop",
        usage=Usage(prompt_tokens=3, completion_tokens=2),
    )


class _RateLimited:
    name = "fake"

    async def complete(self, request: Request) -> Response:
        raise BackendError("slow down", status_code=429)

    def stream(self, request: Request) -> AsyncGenerator[StreamEvent, None]:
        raise BackendError("slow down", status_code=429)


def _client(backend: object, api_key: str = GATEWAY_KEY) -> openai.OpenAI:
    app = create_app(
        SETTINGS,
        backend,  # type: ignore[arg-type]
        served_models=(MODEL,),
        ledger=InMemoryLedger(),
    )
    # max_retries=0: the SDK would otherwise back off and retry a 429, slowing the test.
    return openai.OpenAI(
        base_url="http://testserver/v1",
        api_key=api_key,
        http_client=TestClient(app),
        max_retries=0,
    )


def test_plain_chat_returns_a_reply_the_sdk_can_read() -> None:
    client = _client(FakeBackend([_reply("hello")]))

    completion = client.chat.completions.create(model=MODEL, messages=MESSAGES)

    assert completion.choices[0].message.content == "hello"
    assert completion.choices[0].finish_reason == "stop"
    assert completion.usage is not None
    assert completion.usage.prompt_tokens == 3


def test_models_list_names_the_served_model() -> None:
    client = _client(FakeBackend([_reply()]))

    assert [model.id for model in client.models.list().data] == [MODEL]


def test_backend_429_raises_rate_limit_error() -> None:
    client = _client(_RateLimited())

    with pytest.raises(openai.RateLimitError) as info:
        client.chat.completions.create(model=MODEL, messages=MESSAGES)

    assert info.value.status_code == 429


def test_rejected_field_raises_bad_request_naming_the_field() -> None:
    client = _client(FakeBackend([_reply()]))

    with pytest.raises(openai.BadRequestError) as info:
        client.chat.completions.create(model=MODEL, messages=MESSAGES, tool_choice="required")

    assert "tool_choice" in str(info.value)


def test_sdk_streams_text() -> None:
    events: list[StreamEvent] = [
        TextDelta(text="hel"),
        TextDelta(text="lo"),
        FinishEvent(finish_reason="stop"),
    ]
    client = _client(FakeBackend(streams=[events]))

    stream = client.chat.completions.create(model=MODEL, messages=MESSAGES, stream=True)
    choices = [chunk.choices[0] for chunk in stream]

    assert "".join(choice.delta.content or "" for choice in choices) == "hello"
    assert choices[-1].finish_reason == "stop"


def test_sdk_raises_when_the_stream_fails_midway() -> None:
    events: list[StreamEvent] = [
        TextDelta(text="hel"),
        ErrorEvent(message="Upstream reported an error mid-stream"),
    ]
    client = _client(FakeBackend(streams=[events]))

    stream = client.chat.completions.create(model=MODEL, messages=MESSAGES, stream=True)
    received: list[str] = []
    with pytest.raises(openai.APIError) as info:
        for chunk in stream:
            received.append(chunk.choices[0].delta.content or "")

    # The text before the failure reached the SDK; the error came after it.
    assert "".join(received) == "hel"
    assert "Upstream reported an error mid-stream" in str(info.value)


def test_sdk_stream_helper_accumulates_a_tool_call() -> None:
    events: list[StreamEvent] = [
        ToolCallStart(index=0, id="call_1", name="get_weather"),
        ToolCallArgumentsDelta(index=0, arguments='{"city": '),
        ToolCallArgumentsDelta(index=0, arguments='"Ottawa"}'),
        FinishEvent(finish_reason="tool_calls"),
    ]
    client = _client(FakeBackend(streams=[events]))

    with client.chat.completions.stream(model=MODEL, messages=MESSAGES) as stream:
        message = stream.get_final_completion().choices[0].message

    assert message.content is None
    assert message.tool_calls
    call = message.tool_calls[0]
    assert (call.id, call.function.name) == ("call_1", "get_weather")
    assert call.function.arguments == '{"city": "Ottawa"}'


def test_wrong_key_raises_authentication_error() -> None:
    client = _client(FakeBackend([_reply()]), api_key="wrong-key")

    with pytest.raises(openai.AuthenticationError):
        client.chat.completions.create(model=MODEL, messages=MESSAGES)


def test_sdk_tool_call_round_trip_without_streaming() -> None:
    tool_call_reply = Response(
        id="msg_tool",
        model=MODEL,
        created=0,
        message=Message(
            role="assistant",
            parts=[ToolCallPart(id="call_1", name="get_weather", arguments={"city": "Ottawa"})],
        ),
        finish_reason="tool_calls",
        usage=Usage(prompt_tokens=10, completion_tokens=5),
    )
    client = _client(FakeBackend([tool_call_reply, _reply("It is 18C in Ottawa.")]))
    tools: list[ChatCompletionToolParam] = [
        {
            "type": "function",
            "function": {
                "name": "get_weather",
                "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
            },
        }
    ]

    first = client.chat.completions.create(model=MODEL, messages=MESSAGES, tools=tools)
    tool_calls = first.choices[0].message.tool_calls
    assert tool_calls
    call = tool_calls[0]
    assert isinstance(call, ChatCompletionMessageFunctionToolCall)
    assert call.function.name == "get_weather"

    history: list[ChatCompletionMessageParam] = [
        *MESSAGES,
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.function.name, "arguments": call.function.arguments},
                }
            ],
        },
        {"role": "tool", "tool_call_id": call.id, "content": "18C"},
    ]
    second = client.chat.completions.create(model=MODEL, messages=history, tools=tools)

    assert second.choices[0].message.content == "It is 18C in Ottawa."
