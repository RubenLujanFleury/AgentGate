"""Specs for POST /v1/chat/completions, GET /v1/models, the error envelope, and x-request-id.

The backend is a recording stub, so these tests never call a model.
"""

from collections.abc import AsyncGenerator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agentgate.api.app import create_app
from agentgate.config import Settings
from agentgate.core.errors import BackendError
from agentgate.core.stream import StreamEvent
from agentgate.core.types import Message, Request, Response, TextPart, Usage

MODEL = "claude-haiku-5-5"
GATEWAY_KEY = "gw-test-key"
AUTH = {"Authorization": f"Bearer {GATEWAY_KEY}"}
SETTINGS = Settings(
    commit_hash="abc1234",
    database_url="postgresql://unused",
    anthropic_api_key="k",
    gateway_api_key=GATEWAY_KEY,
)
BODY: dict[str, Any] = {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}


def _reply() -> Response:
    return Response(
        id="msg_1",
        model=MODEL,
        created=0,
        message=Message(role="assistant", parts=[TextPart(text="hello")]),
        finish_reason="stop",
        usage=Usage(prompt_tokens=3, completion_tokens=2),
    )


class _RecordingBackend:
    name = "fake"
    supports_tools = True

    def __init__(self, error: BackendError | None = None) -> None:
        self.requests: list[Request] = []
        self._error = error

    async def complete(self, request: Request) -> Response:
        self.requests.append(request)
        if self._error is not None:
            raise self._error
        return _reply()

    def stream(self, request: Request) -> AsyncGenerator[StreamEvent, None]:
        self.requests.append(request)
        raise NotImplementedError


def _client(backend: _RecordingBackend) -> TestClient:
    return TestClient(create_app(SETTINGS, backend, served_models=(MODEL,)), headers=AUTH)


def test_chat_returns_an_openai_shaped_reply_and_sends_core_request() -> None:
    backend = _RecordingBackend()

    response = _client(backend).post("/v1/chat/completions", json=BODY)

    assert response.status_code == 200
    body = response.json()
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["content"] == "hello"
    assert body["usage"]["total_tokens"] == 5
    assert backend.requests[0].messages[0].parts == [TextPart(text="hi")]


def test_unknown_field_returns_400_envelope_naming_it() -> None:
    response = _client(_RecordingBackend()).post(
        "/v1/chat/completions", json={**BODY, "top_p": 0.9}
    )

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["type"] == "invalid_request_error"
    assert "top_p" in error["message"]


def test_unsupported_feature_returns_400_with_unsupported_parameter_code() -> None:
    response = _client(_RecordingBackend()).post(
        "/v1/chat/completions", json={**BODY, "tool_choice": "required"}
    )

    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == "unsupported_parameter"
    assert "tool_choice" in error["message"]


def test_missing_messages_returns_400_envelope() -> None:
    response = _client(_RecordingBackend()).post("/v1/chat/completions", json={"model": MODEL})

    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_request_error"


def test_upstream_status_is_passed_through_in_the_envelope() -> None:
    backend = _RecordingBackend(error=BackendError("Upstream returned an error status", 429))

    response = _client(backend).post("/v1/chat/completions", json=BODY)

    assert response.status_code == 429
    assert response.json()["error"]["type"] == "api_error"


def test_backend_error_without_status_is_502() -> None:
    backend = _RecordingBackend(error=BackendError("Upstream request failed or timed out"))

    response = _client(backend).post("/v1/chat/completions", json=BODY)

    assert response.status_code == 502


def test_models_lists_the_served_models() -> None:
    response = _client(_RecordingBackend()).get("/v1/models")

    assert response.status_code == 200
    assert [m["id"] for m in response.json()["data"]] == [MODEL]


def test_access_log_line_carries_the_request_id(caplog: pytest.LogCaptureFixture) -> None:
    client = _client(_RecordingBackend())

    with caplog.at_level("INFO", logger="agentgate.access"):
        response = client.post("/v1/chat/completions", json=BODY)

    rid = response.headers["x-request-id"]
    assert f"request_id={rid}" in caplog.text
    assert "POST /v1/chat/completions 200" in caplog.text


def test_request_id_is_on_success_and_error_and_differs_per_request() -> None:
    client = _client(_RecordingBackend())

    ok = client.post("/v1/chat/completions", json=BODY)
    bad = client.post("/v1/chat/completions", json={"model": MODEL})

    assert ok.headers["x-request-id"]
    assert bad.headers["x-request-id"]
    assert ok.headers["x-request-id"] != bad.headers["x-request-id"]


@pytest.mark.parametrize("stream", [False, True])
def test_a_model_the_gateway_does_not_serve_is_a_404_with_no_upstream_call(stream: bool) -> None:
    backend = _RecordingBackend()

    response = _client(backend).post(
        "/v1/chat/completions", json={**BODY, "model": "gpt-unknown", "stream": stream}
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "model_not_found"
    assert "gpt-unknown" in response.json()["error"]["message"]
    assert backend.requests == []
