"""Specs for stream: true on POST /v1/chat/completions.

Run: uv run pytest tests/unit/test_stream_route.py -q
Backends are the scripted fake, or the Anthropic adapter over a recorded stream. No network calls.
"""

import json
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from agentgate.api.app import create_app
from agentgate.backends.anthropic import AnthropicBackend
from agentgate.backends.base import Backend
from agentgate.backends.fake import FakeBackend
from agentgate.backends.openai_compat import OpenAICompatBackend
from agentgate.config import Settings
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
BODY: dict[str, Any] = {
    "model": MODEL,
    "messages": [{"role": "user", "content": "hi"}],
    "stream": True,
}
FIXTURE = Path(__file__).parent.parent / "fixtures" / "anthropic_stream_tool_use.sse"
USAGE = UsageEvent(usage=Usage(prompt_tokens=3, completion_tokens=2))
STOP = FinishEvent(finish_reason="stop")
TEXT_STREAM: list[StreamEvent] = [TextDelta(text="hel"), TextDelta(text="lo"), USAGE, STOP]


class _RefusingBackend:
    """Fails before the stream opens, like an adapter whose upstream answers with an error."""

    name = "fake"
    supports_tools = True

    def __init__(self, error: BackendError) -> None:
        self._error = error

    async def complete(self, request: Request) -> Response:
        raise NotImplementedError

    async def stream(self, request: Request) -> AsyncGenerator[StreamEvent, None]:
        raise self._error
        yield  # makes this an async generator


def _client(backend: Backend, ledger: InMemoryLedger | None = None) -> TestClient:
    app = create_app(SETTINGS, backend, served_models=(MODEL,), ledger=ledger or InMemoryLedger())
    return TestClient(app, headers=AUTH)


def _post(events: list[StreamEvent], **extra: object) -> Any:
    return _client(FakeBackend(streams=[events])).post(
        "/v1/chat/completions", json={**BODY, **extra}
    )


def _data(response: Any) -> list[str]:
    """The payload of every SSE event. Fails if anything but single data lines was sent."""
    *events, end = response.text.split("\n\n")
    assert end == ""
    assert all(event.startswith("data: ") and "\n" not in event for event in events)
    return [event.removeprefix("data: ") for event in events]


def _chunks(response: Any) -> list[dict[str, Any]]:
    assert response.status_code == 200
    *chunks, done = _data(response)
    assert done == "[DONE]"
    return [json.loads(chunk) for chunk in chunks]


def _deltas(chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [chunk["choices"][0]["delta"] for chunk in chunks]


# --- text ---


def test_text_reply_streams_role_then_text_then_finish_then_done() -> None:
    response = _post(TEXT_STREAM)

    chunks = _chunks(response)
    assert response.headers["content-type"].startswith("text/event-stream")
    assert _deltas(chunks) == [
        {"role": "assistant", "content": ""},
        {"content": "hel"},
        {"content": "lo"},
        {},
    ]
    assert [c["choices"][0]["finish_reason"] for c in chunks] == [None, None, None, "stop"]
    assert all(c["choices"][0]["index"] == 0 for c in chunks)


def test_every_chunk_carries_the_same_id_model_and_created() -> None:
    chunks = _chunks(_post(TEXT_STREAM))

    assert {c["object"] for c in chunks} == {"chat.completion.chunk"}
    assert {c["model"] for c in chunks} == {MODEL}
    assert len({(c["id"], c["created"]) for c in chunks}) == 1
    assert chunks[0]["id"]


def test_a_thousand_chunks_keep_order_and_count() -> None:
    texts = [f"{n} " for n in range(1000)]

    deltas = _deltas(_chunks(_post([*(TextDelta(text=t) for t in texts), STOP])))

    assert [d["content"] for d in deltas[1:-1]] == texts


def test_text_with_line_breaks_stays_in_one_event() -> None:
    text = "a\n\nb\r\u2028\u0085c"

    assert _deltas(_chunks(_post([TextDelta(text=text), STOP])))[1] == {"content": text}


# --- tool calls ---


def test_tool_call_streams_as_indexed_fragments() -> None:
    chunks = _chunks(
        _post(
            [
                ToolCallStart(index=0, id="call_1", name="get_weather"),
                ToolCallArgumentsDelta(index=0, arguments='{"city": '),
                ToolCallArgumentsDelta(index=0, arguments='"Ottawa"}'),
                FinishEvent(finish_reason="tool_calls"),
            ]
        )
    )

    start = {
        "index": 0,
        "id": "call_1",
        "type": "function",
        "function": {"name": "get_weather", "arguments": ""},
    }
    assert _deltas(chunks) == [
        # null, as in a non-streaming tool-only reply. A client that sends "" back in its
        # history would give Anthropic an empty text block, which it rejects.
        {"role": "assistant", "content": None},
        {"tool_calls": [start]},
        {"tool_calls": [{"index": 0, "function": {"arguments": '{"city": '}}]},
        {"tool_calls": [{"index": 0, "function": {"arguments": '"Ottawa"}'}}]},
        {},
    ]
    assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"


def test_interleaved_tool_call_arguments_reassemble_by_index() -> None:
    deltas = _deltas(
        _chunks(
            _post(
                [
                    ToolCallStart(index=0, id="call_a", name="get_weather"),
                    ToolCallStart(index=1, id="call_b", name="get_weather"),
                    ToolCallArgumentsDelta(index=1, arguments='{"city": "Par'),
                    ToolCallArgumentsDelta(index=0, arguments='{"city": "Ott'),
                    ToolCallArgumentsDelta(index=1, arguments='is"}'),
                    ToolCallArgumentsDelta(index=0, arguments='awa"}'),
                    FinishEvent(finish_reason="tool_calls"),
                ]
            )
        )
    )

    assert _reassemble(deltas) == {0: {"city": "Ottawa"}, 1: {"city": "Paris"}}


def test_anthropic_tool_stream_reaches_the_client_as_tool_call_fragments() -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(200, content=FIXTURE.read_bytes()))
    backend = AnthropicBackend(api_key="k", client=httpx.AsyncClient(transport=transport))

    chunks = _chunks(_client(backend).post("/v1/chat/completions", json=BODY))

    deltas = _deltas(chunks)
    assert "".join(d.get("content") or "" for d in deltas) == "Okay, let's check"
    assert _reassemble(deltas) == {0: {"location": "San Francisco, CA"}}
    assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"


def _reassemble(deltas: list[dict[str, Any]]) -> dict[int, Any]:
    arguments: dict[int, str] = {}
    for delta in deltas:
        for call in delta.get("tool_calls", []):
            index = call["index"]
            arguments[index] = arguments.get(index, "") + call["function"]["arguments"]
    return {index: json.loads(text) for index, text in arguments.items()}


# --- usage ---


def test_include_usage_adds_one_final_usage_chunk() -> None:
    *rest, last = _chunks(_post(TEXT_STREAM, stream_options={"include_usage": True}))

    assert last["choices"] == []
    assert last["usage"] == {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
    # OpenAI sends usage: null on every chunk before it.
    assert [chunk["usage"] for chunk in rest] == [None] * 4


@pytest.mark.parametrize("extra", [{}, {"stream_options": {"include_usage": False}}])
def test_no_usage_is_sent_unless_asked_for(extra: dict[str, object]) -> None:
    chunks = _chunks(_post(TEXT_STREAM, **extra))

    assert len(chunks) == 4
    assert all("usage" not in chunk for chunk in chunks)


def test_include_usage_without_upstream_usage_sends_no_made_up_totals() -> None:
    chunks = _chunks(_post([TextDelta(text="hi"), STOP], stream_options={"include_usage": True}))

    assert all(chunk["choices"] for chunk in chunks)


# --- not a stream ---


def test_stream_false_still_returns_the_json_completion() -> None:
    reply = Response(
        id="msg_1",
        model=MODEL,
        created=0,
        message=Message(role="assistant", parts=[TextPart(text="hello")]),
        finish_reason="stop",
        usage=Usage(prompt_tokens=3, completion_tokens=2),
    )

    response = _client(FakeBackend([reply])).post(
        "/v1/chat/completions", json={**BODY, "stream": False}
    )

    assert response.headers["content-type"] == "application/json"
    assert response.json()["object"] == "chat.completion"
    assert response.json()["choices"][0]["message"]["content"] == "hello"


def test_wrong_key_on_a_streaming_request_is_a_json_401() -> None:
    response = _client(FakeBackend(streams=[TEXT_STREAM])).post(
        "/v1/chat/completions", json=BODY, headers={"Authorization": "Bearer wrong"}
    )

    assert response.status_code == 401
    assert response.headers["content-type"] == "application/json"
    assert response.json()["error"]["code"] == "invalid_api_key"


@pytest.mark.parametrize(
    ("field", "value"), [("messages", []), ("top_p", 0.9), ("tool_choice", "required")]
)
def test_invalid_streaming_request_is_a_json_400(field: str, value: object) -> None:
    response = _post(TEXT_STREAM, **{field: value})

    assert response.status_code == 400
    assert response.headers["content-type"] == "application/json"
    assert field in response.json()["error"]["message"]


@pytest.mark.parametrize(
    ("backend", "status"),
    [
        (_RefusingBackend(BackendError("slow down", status_code=429)), 429),
        (_RefusingBackend(BackendError("connection reset")), 502),
        (OpenAICompatBackend(base_url="http://unused"), 502),
        # One failure per attempt, so the retries run out and the last one is the answer.
        (FakeBackend(streams=[[ErrorEvent(message="broke at once")]] * 3), 502),
    ],
)
def test_failure_before_the_first_chunk_is_a_json_error(backend: Backend, status: int) -> None:
    ledger = InMemoryLedger()

    response = _client(backend, ledger).post("/v1/chat/completions", json=BODY)

    assert response.status_code == status
    assert response.json()["error"]["type"] == "api_error"
    assert [row.status for row in ledger.rows] == [status]


# --- mid-stream failure, ledger ---


def test_failure_after_the_first_chunk_sends_an_error_and_no_done() -> None:
    ledger = InMemoryLedger()
    backend = FakeBackend(streams=[[TextDelta(text="hel"), ErrorEvent(message="upstream broke")]])

    response = _client(backend, ledger).post("/v1/chat/completions", json=BODY)

    *chunks, last = [json.loads(data) for data in _data(response)]
    assert _deltas(chunks) == [{"role": "assistant", "content": ""}, {"content": "hel"}]
    assert last == {"error": {"message": "upstream broke", "type": "api_error", "code": None}}
    assert [row.status for row in ledger.rows] == [502]


def test_a_timeout_after_the_first_chunk_sends_backend_timeout_and_no_done() -> None:
    ledger = InMemoryLedger()
    timed_out = ErrorEvent(message="Upstream timed out mid-stream", timeout=True)
    backend = FakeBackend(streams=[[TextDelta(text="hel"), timed_out]])

    response = _client(backend, ledger).post("/v1/chat/completions", json=BODY)

    *chunks, last = [json.loads(data) for data in _data(response)]
    assert _deltas(chunks) == [{"role": "assistant", "content": ""}, {"content": "hel"}]
    assert last == {
        "error": {
            "message": "The backend timed out.",
            "type": "api_error",
            "code": "backend_timeout",
        }
    }
    assert "[DONE]" not in response.text
    assert [row.status for row in ledger.rows] == [502]


def test_a_crash_mid_stream_is_not_recorded_as_a_success() -> None:
    class Crashing(FakeBackend):
        async def stream(self, request: Request) -> AsyncGenerator[StreamEvent, None]:
            yield TextDelta(text="hel")
            raise RuntimeError("bug")

    ledger = InMemoryLedger()

    with pytest.raises(RuntimeError):
        _client(Crashing([], [[STOP]]), ledger).post("/v1/chat/completions", json=BODY)

    assert [row.status for row in ledger.rows] == [500]


def test_finished_stream_writes_one_ledger_row_with_its_tokens() -> None:
    ledger = InMemoryLedger()
    backend = FakeBackend(streams=[TEXT_STREAM])

    response = _client(backend, ledger).post("/v1/chat/completions", json=BODY)

    assert len(ledger.rows) == 1
    row = ledger.rows[0]
    assert row.request_id == response.headers["x-request-id"]
    assert (row.status, row.served_model) == (200, MODEL)
    assert (row.input_tokens, row.output_tokens) == (3, 2)
