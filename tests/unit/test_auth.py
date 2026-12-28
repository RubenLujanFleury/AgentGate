"""Specs for the gateway API key. Every chat and models request needs `Authorization: Bearer <key>`.

Health and version stay open. Missing or wrong keys get a 401 in the OpenAI error envelope.
"""

from collections.abc import AsyncGenerator
from typing import Any

from fastapi.testclient import TestClient

from agentgate.api.app import create_app
from agentgate.config import Settings
from agentgate.core.stream import StreamEvent
from agentgate.core.types import Message, Request, Response, TextPart, Usage

GATEWAY_KEY = "gw-test-key"
MODEL = "claude-haiku-5-5"
SETTINGS = Settings(
    commit_hash="abc1234",
    database_url="postgresql://unused",
    anthropic_api_key="k",
    gateway_api_key=GATEWAY_KEY,
)
BODY: dict[str, Any] = {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}


class _Backend:
    name = "fake"
    supports_tools = True

    async def complete(self, request: Request) -> Response:
        return Response(
            id="msg_1",
            model=MODEL,
            created=0,
            message=Message(role="assistant", parts=[TextPart(text="hello")]),
            finish_reason="stop",
            usage=Usage(prompt_tokens=1, completion_tokens=1),
        )

    def stream(self, request: Request) -> AsyncGenerator[StreamEvent, None]:
        raise NotImplementedError


def _client(headers: dict[str, str] | None = None) -> TestClient:
    app = create_app(SETTINGS, _Backend(), served_models=(MODEL,))
    return TestClient(app, headers=headers or {})


def _assert_invalid_key(response: Any) -> None:
    assert response.status_code == 401
    error = response.json()["error"]
    assert error["type"] == "invalid_request_error"
    assert error["code"] == "invalid_api_key"


def test_chat_without_a_key_returns_401() -> None:
    response = _client().post("/v1/chat/completions", json=BODY)

    _assert_invalid_key(response)


def test_chat_with_a_wrong_key_returns_401() -> None:
    response = _client({"Authorization": "Bearer not-the-key"}).post(
        "/v1/chat/completions", json=BODY
    )

    _assert_invalid_key(response)


def test_chat_with_the_wrong_scheme_returns_401() -> None:
    response = _client({"Authorization": f"Basic {GATEWAY_KEY}"}).post(
        "/v1/chat/completions", json=BODY
    )

    _assert_invalid_key(response)


def test_chat_with_the_right_key_succeeds() -> None:
    response = _client({"Authorization": f"Bearer {GATEWAY_KEY}"}).post(
        "/v1/chat/completions", json=BODY
    )

    assert response.status_code == 200


def test_models_requires_a_key() -> None:
    _assert_invalid_key(_client().get("/v1/models"))
    assert _client({"Authorization": f"Bearer {GATEWAY_KEY}"}).get("/v1/models").status_code == 200


def test_health_and_version_stay_open() -> None:
    client = _client()

    assert client.get("/health").status_code == 200
    assert client.get("/version").status_code == 200
