"""Specs for request, auth, backend, and stream spans (issue #48).

Spans go to an in-memory exporter. No collector, no network.
Run: uv run pytest tests/unit/test_request_spans.py -q
"""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from agentgate.api.app import create_app
from agentgate.backends.fake import FakeBackend
from agentgate.config import Settings
from agentgate.core.stream import FinishEvent, StreamEvent, TextDelta, UsageEvent
from agentgate.core.types import Message, Response, TextPart, Usage
from agentgate.observability.otel import OtelRecorder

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
REPLY = Response(
    id="msg_1",
    model=MODEL,
    created=0,
    message=Message(role="assistant", parts=[TextPart(text="hello")]),
    finish_reason="stop",
    usage=Usage(prompt_tokens=3, completion_tokens=2),
)
STREAM: list[StreamEvent] = [
    TextDelta(text="hel"),
    TextDelta(text="lo"),
    UsageEvent(usage=Usage(prompt_tokens=3, completion_tokens=2)),
    FinishEvent(finish_reason="stop"),
]


@pytest.fixture
def exporter() -> InMemorySpanExporter:
    return InMemorySpanExporter()


def _client(backend: FakeBackend, exporter: InMemorySpanExporter) -> TestClient:
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    app = create_app(
        SETTINGS,
        backend,
        served_models=(MODEL,),
        recorder=OtelRecorder(tracer_provider=provider),
    )
    return TestClient(app, headers=AUTH)


def _by_name(spans: list[ReadableSpan]) -> dict[str, ReadableSpan]:
    names = [span.name for span in spans]
    assert len(names) == len(set(names)), f"span names are not unique: {names}"
    return {span.name: span for span in spans}


def test_plain_request_produces_request_auth_and_backend_spans(
    exporter: InMemorySpanExporter,
) -> None:
    client = _client(FakeBackend(script=[REPLY]), exporter)

    response = client.post("/v1/chat/completions", json=BODY)

    assert response.status_code == 200
    spans = _by_name(list(exporter.get_finished_spans()))
    assert set(spans) == {"request", "auth", "backend.call"}
    request, auth, backend = spans["request"], spans["auth"], spans["backend.call"]

    # Parent links: auth and the backend call hang off the request span, in one trace.
    assert request.parent is None
    assert auth.parent is not None and auth.parent.span_id == request.context.span_id
    assert backend.parent is not None and backend.parent.span_id == request.context.span_id
    assert {span.context.trace_id for span in spans.values()} == {request.context.trace_id}

    # The request ID is the one on the response header, and every span carries it.
    request_id = response.headers["x-request-id"]
    for span in spans.values():
        assert span.attributes is not None
        assert span.attributes["request.id"] == request_id


def test_backend_span_has_genai_attributes(exporter: InMemorySpanExporter) -> None:
    client = _client(FakeBackend(script=[REPLY]), exporter)

    client.post("/v1/chat/completions", json=BODY)

    attrs = _by_name(list(exporter.get_finished_spans()))["backend.call"].attributes
    assert attrs is not None
    assert attrs["gen_ai.request.model"] == MODEL
    assert attrs["gen_ai.usage.input_tokens"] == 3
    assert attrs["gen_ai.usage.output_tokens"] == 2
    assert attrs["gen_ai.response.finish_reason"] == "stop"


def test_rejected_key_is_recorded_on_the_auth_span(exporter: InMemorySpanExporter) -> None:
    client = _client(FakeBackend(script=[REPLY]), exporter)

    response = client.post(
        "/v1/chat/completions", json=BODY, headers={"Authorization": "Bearer wrong"}
    )

    assert response.status_code == 401
    spans = _by_name(list(exporter.get_finished_spans()))
    assert spans["auth"].attributes is not None
    assert spans["auth"].attributes["auth.result"] == "rejected"
    assert spans["request"].attributes is not None
    assert spans["request"].attributes["http.response.status_code"] == 401
    assert "backend.call" not in spans


def test_streamed_request_span_stays_open_until_the_stream_ends(
    exporter: InMemorySpanExporter,
) -> None:
    client = _client(FakeBackend(streams=[STREAM]), exporter)

    with client.stream("POST", "/v1/chat/completions", json={**BODY, "stream": True}) as response:
        # The body has not been read, so the stream is still open and its span is not ended.
        assert "stream" not in {span.name for span in exporter.get_finished_spans()}
        response.read()

    spans = _by_name(list(exporter.get_finished_spans()))
    stream = spans["stream"]
    request = spans["request"]
    assert stream.parent is not None and stream.parent.span_id == request.context.span_id
    assert stream.attributes is not None
    assert stream.attributes["request.id"] == response.headers["x-request-id"]
    assert stream.attributes["gen_ai.usage.output_tokens"] == 2
    assert stream.attributes["gen_ai.response.finish_reason"] == "stop"
    assert isinstance(stream.attributes["time_to_first_token_ms"], float)
    assert stream.end_time is not None and stream.end_time >= stream.start_time  # type: ignore[operator]
