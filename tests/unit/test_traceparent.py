"""Specs for continuing an incoming W3C traceparent header (issue #49).

Spans go to an in-memory exporter. No collector, no network.
Run: uv run pytest tests/unit/test_traceparent.py -q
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
TRACE_ID = "0af7651916cd43dd8448eb211c80319c"
PARENT_ID = "b7ad6b7169203331"
VALID_TRACEPARENT = f"00-{TRACE_ID}-{PARENT_ID}-01"


@pytest.fixture
def exporter() -> InMemorySpanExporter:
    return InMemorySpanExporter()


def _client(exporter: InMemorySpanExporter) -> TestClient:
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    app = create_app(
        SETTINGS,
        FakeBackend(script=[REPLY]),
        served_models=(MODEL,),
        recorder=OtelRecorder(tracer_provider=provider),
    )
    return TestClient(app, headers=AUTH)


def _request_span(exporter: InMemorySpanExporter) -> ReadableSpan:
    spans = [span for span in exporter.get_finished_spans() if span.name == "request"]
    assert len(spans) == 1
    return spans[0]


def test_valid_traceparent_is_continued_not_replaced(exporter: InMemorySpanExporter) -> None:
    client = _client(exporter)

    client.post("/v1/chat/completions", json=BODY, headers={"traceparent": VALID_TRACEPARENT})

    request = _request_span(exporter)
    # The request span joins the caller's trace and hangs off the caller's span.
    assert format(request.context.trace_id, "032x") == TRACE_ID
    assert request.parent is not None
    assert format(request.parent.span_id, "016x") == PARENT_ID
    # The child spans stay in that same trace.
    assert {span.context.trace_id for span in exporter.get_finished_spans()} == {
        request.context.trace_id
    }


def test_request_without_traceparent_starts_a_new_trace(exporter: InMemorySpanExporter) -> None:
    client = _client(exporter)

    client.post("/v1/chat/completions", json=BODY)

    request = _request_span(exporter)
    assert request.parent is None
    assert format(request.context.trace_id, "032x") != TRACE_ID


@pytest.mark.parametrize(
    "header",
    [
        "not-a-traceparent",
        f"00-{TRACE_ID}-{PARENT_ID}",  # missing flags
        f"00-{TRACE_ID[:-2]}-{PARENT_ID}-01",  # trace id too short
        f"00-{'0' * 32}-{PARENT_ID}-01",  # all-zero trace id is invalid
        f"00-{TRACE_ID}-{'0' * 16}-01",  # all-zero parent id is invalid
        f"ff-{TRACE_ID}-{PARENT_ID}-01",  # version ff is forbidden
        f"00-X{TRACE_ID[1:]}-{PARENT_ID}-01",  # non-hex digit
    ],
)
def test_malformed_traceparent_is_ignored_and_a_new_trace_starts(
    exporter: InMemorySpanExporter, header: str
) -> None:
    client = _client(exporter)

    response = client.post("/v1/chat/completions", json=BODY, headers={"traceparent": header})

    assert response.status_code == 200
    request = _request_span(exporter)
    assert request.parent is None
    assert format(request.context.trace_id, "032x") != TRACE_ID
