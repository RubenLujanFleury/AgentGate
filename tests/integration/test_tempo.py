"""Direct OTLP round trip against a running Tempo: write a span, read the trace back.

Skipped unless TEMPO_URL (the OTLP/HTTP base, for example http://127.0.0.1:4318) and
TEMPO_TEST_QUERY_URL (the query API, for example http://127.0.0.1:3200) are set. These are host
addresses. They are not the in-network TEMPO_QUERY_URL that the Makefile passes to Compose. Start
the stack with the commands in docs/observability.md first. No model calls are made.
"""

import os
import time

import httpx
import pytest
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor

TEMPO_URL = os.environ.get("TEMPO_URL")
TEMPO_TEST_QUERY_URL = os.environ.get("TEMPO_TEST_QUERY_URL")

pytestmark = pytest.mark.skipif(
    not (TEMPO_URL and TEMPO_TEST_QUERY_URL),
    reason="set TEMPO_URL and TEMPO_TEST_QUERY_URL to run",
)


def _write_span(name: str) -> str:
    provider = TracerProvider()
    provider.add_span_processor(
        SimpleSpanProcessor(OTLPSpanExporter(endpoint=f"{TEMPO_URL}/v1/traces"))
    )
    tracer = provider.get_tracer("agentgate-tempo-test")
    with tracer.start_as_current_span(name) as span:
        trace_id = format(span.get_span_context().trace_id, "032x")
    provider.force_flush()
    provider.shutdown()
    return trace_id


def _wait_for_trace(trace_id: str, timeout: float = 60.0) -> httpx.Response:
    deadline = time.monotonic() + timeout
    while True:
        response = httpx.get(f"{TEMPO_TEST_QUERY_URL}/api/traces/{trace_id}", timeout=10)
        if response.status_code == 200:
            return response
        if time.monotonic() > deadline:
            raise AssertionError(f"trace {trace_id} not readable: HTTP {response.status_code}")
        time.sleep(2)


def test_written_span_is_readable_from_tempo() -> None:
    name = f"tempo-roundtrip-{time.time_ns()}"
    trace_id = _write_span(name)
    response = _wait_for_trace(trace_id)
    assert name in response.text
