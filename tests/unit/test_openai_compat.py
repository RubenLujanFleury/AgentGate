"""Specs for the OpenAI-compatible adapter.

The HTTP layer is httpx.MockTransport, so no network calls.
"""

import asyncio
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from agentgate.backends.openai_compat import OpenAICompatBackend
from agentgate.core.errors import BackendError
from agentgate.core.types import (
    Message,
    Request,
    TextPart,
    ToolCallPart,
    ToolDefinition,
    ToolResultPart,
)

BASE_URL = "http://localhost:11434/v1"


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
