"""Specs for the request ledger: one row per chat request, written through the route.

The backend is a recording stub, so these tests never call a model.
"""

from collections.abc import AsyncGenerator
from typing import Any

from fastapi.testclient import TestClient

from agentgate.api.app import create_app
from agentgate.config import Settings
from agentgate.core.errors import BackendError
from agentgate.core.stream import StreamEvent
from agentgate.core.types import Message, Request, Response, TextPart, Usage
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
BODY: dict[str, Any] = {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}


class _Backend:
    name = "fake"
    supports_tools = True

    def __init__(self, error: BackendError | None = None) -> None:
        self._error = error

    async def complete(self, request: Request) -> Response:
        if self._error is not None:
            raise self._error
        return Response(
            id="msg_1",
            model=MODEL,
            created=0,
            message=Message(role="assistant", parts=[TextPart(text="hello")]),
            finish_reason="stop",
            usage=Usage(prompt_tokens=3, completion_tokens=2),
        )

    def stream(self, request: Request) -> AsyncGenerator[StreamEvent, None]:
        raise NotImplementedError


def _client(backend: _Backend, ledger: InMemoryLedger) -> TestClient:
    app = create_app(
        SETTINGS,
        backend,
        served_models=(MODEL,),
        ledger=ledger,
    )
    return TestClient(app, headers=AUTH)


def test_successful_chat_writes_one_row_with_tokens_and_served_model() -> None:
    ledger = InMemoryLedger()

    response = _client(_Backend(), ledger).post("/v1/chat/completions", json=BODY)

    assert response.status_code == 200
    assert len(ledger.rows) == 1
    row = ledger.rows[0]
    assert row.request_id == response.headers["x-request-id"]
    assert row.status == 200
    assert row.requested_model == MODEL
    assert row.served_model == MODEL
    assert row.backend == "fake"
    assert row.ingress_format == "openai"
    assert row.input_tokens == 3
    assert row.output_tokens == 2
    assert row.key_id is None
    assert row.fallback_used is False
    assert row.partial is False
    assert row.total_latency_ms >= 0


def test_backend_error_writes_a_row_with_the_upstream_status() -> None:
    ledger = InMemoryLedger()
    backend = _Backend(BackendError("slow down", status_code=429))

    response = _client(backend, ledger).post("/v1/chat/completions", json=BODY)

    assert response.status_code == 429
    assert len(ledger.rows) == 1
    row = ledger.rows[0]
    assert row.status == 429
    assert row.served_model is None
    assert row.input_tokens is None
    assert row.output_tokens is None


def test_backend_error_without_upstream_status_writes_502() -> None:
    ledger = InMemoryLedger()
    backend = _Backend(BackendError("connection reset"))

    _client(backend, ledger).post("/v1/chat/completions", json=BODY)

    assert [row.status for row in ledger.rows] == [502]


def test_rejected_field_writes_a_400_row() -> None:
    ledger = InMemoryLedger()

    response = _client(_Backend(), ledger).post(
        "/v1/chat/completions", json={**BODY, "tool_choice": "required"}
    )

    assert response.status_code == 400
    assert [row.status for row in ledger.rows] == [400]


def test_models_list_writes_no_row() -> None:
    ledger = InMemoryLedger()

    _client(_Backend(), ledger).get("/v1/models")

    assert ledger.rows == []
