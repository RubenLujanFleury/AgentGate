"""Specs for tool calls on POST /v1/chat/completions, without streaming.

The backend is a recording stub, so these tests never call a model.
"""

from collections.abc import AsyncGenerator
from typing import Any

from fastapi.testclient import TestClient

from agentgate.api.app import create_app
from agentgate.config import Settings
from agentgate.core.stream import StreamEvent
from agentgate.core.types import (
    Message,
    Request,
    Response,
    TextPart,
    ToolCallPart,
    ToolResultPart,
    Usage,
)
from agentgate.storage.ledger import InMemoryLedger

MODEL = "claude-haiku-5-5"
GATEWAY_KEY = "gw-test-key"
AUTH = {"Authorization": f"Bearer {GATEWAY_KEY}"}
SETTINGS = Settings(
    commit_hash="abc1234",
    database_url="postgresql://unused",
    anthropic_api_key="k",
    gateway_api_key=GATEWAY_KEY,
)
TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Weather for a city",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
        },
    }
]


class _ScriptedBackend:
    name = "fake"
    supports_tools = True

    def __init__(self, replies: list[Response]) -> None:
        self._replies = replies
        self.requests: list[Request] = []

    async def complete(self, request: Request) -> Response:
        self.requests.append(request)
        return self._replies.pop(0)

    def stream(self, request: Request) -> AsyncGenerator[StreamEvent, None]:
        raise NotImplementedError


def _tool_call_reply() -> Response:
    return Response(
        id="msg_1",
        model=MODEL,
        created=0,
        message=Message(
            role="assistant",
            parts=[ToolCallPart(id="call_1", name="get_weather", arguments={"city": "Ottawa"})],
        ),
        finish_reason="tool_calls",
        usage=Usage(prompt_tokens=10, completion_tokens=5),
    )


def _text_reply() -> Response:
    return Response(
        id="msg_2",
        model=MODEL,
        created=0,
        message=Message(role="assistant", parts=[TextPart(text="It is 18C in Ottawa.")]),
        finish_reason="stop",
        usage=Usage(prompt_tokens=20, completion_tokens=8),
    )


def _client(backend: _ScriptedBackend) -> TestClient:
    app = create_app(SETTINGS, backend, served_models=(MODEL,), ledger=InMemoryLedger())
    return TestClient(app, headers=AUTH)


def test_tool_call_round_trip_through_the_route() -> None:
    backend = _ScriptedBackend([_tool_call_reply(), _text_reply()])
    client = _client(backend)

    first = client.post(
        "/v1/chat/completions",
        json={
            "model": MODEL,
            "messages": [{"role": "user", "content": "Weather in Ottawa?"}],
            "tools": TOOLS,
        },
    )

    assert first.status_code == 200
    choice = first.json()["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    assert choice["message"]["content"] is None
    call = choice["message"]["tool_calls"][0]
    assert call["id"] == "call_1"
    assert call["function"] == {"name": "get_weather", "arguments": '{"city": "Ottawa"}'}
    assert backend.requests[0].tools[0].name == "get_weather"

    second = client.post(
        "/v1/chat/completions",
        json={
            "model": MODEL,
            "messages": [
                {"role": "user", "content": "Weather in Ottawa?"},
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
                {"role": "tool", "tool_call_id": "call_1", "content": "18C"},
            ],
            "tools": TOOLS,
        },
    )

    assert second.status_code == 200
    assert second.json()["choices"][0]["message"]["content"] == "It is 18C in Ottawa."
    sent = backend.requests[1].messages
    assert sent[1].parts == [
        ToolCallPart(id="call_1", name="get_weather", arguments={"city": "Ottawa"})
    ]
    assert sent[2].parts == [ToolResultPart(tool_call_id="call_1", content="18C")]


def test_tool_choice_other_than_auto_is_rejected_by_name() -> None:
    client = _client(_ScriptedBackend([_text_reply()]))

    response = client.post(
        "/v1/chat/completions",
        json={
            "model": MODEL,
            "messages": [{"role": "user", "content": "hi"}],
            "tools": TOOLS,
            "tool_choice": "required",
        },
    )

    assert response.status_code == 400
    assert "tool_choice" in response.json()["error"]["message"]
