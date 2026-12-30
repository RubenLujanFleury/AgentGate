"""Specs for OTLP export from the gateway to the Collector (issue #52).

A local HTTP server stands in for the Collector: it counts the OTLP POSTs it receives.
Run: uv run pytest tests/unit/test_otlp_export.py -q
"""

import logging
import socket
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agentgate.api.app import create_app
from agentgate.backends.fake import FakeBackend
from agentgate.config import Settings
from agentgate.core.types import Message, Response, TextPart, Usage
from agentgate.observability import NoopRecorder, make_recorder
from agentgate.observability.otel import otlp_recorder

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


class _Receiver(BaseHTTPRequestHandler):
    paths: list[str] = []

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        _Receiver.paths.append(self.path)
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        return None


@pytest.fixture
def collector() -> Iterator[str]:
    """A fake Collector on a free port. Yields its base URL; _Receiver.paths holds the POSTs."""
    _Receiver.paths = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Receiver)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def _closed_port_url() -> str:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"http://127.0.0.1:{port}"


def _client(recorder: Any) -> TestClient:
    app = create_app(
        SETTINGS,
        FakeBackend(script=[REPLY]),
        served_models=(MODEL,),
        recorder=recorder,
    )
    return TestClient(app, headers=AUTH)


def test_on_exports_the_request_spans_to_the_collector(collector: str) -> None:
    recorder, tracer_provider, meter_provider = otlp_recorder(collector)

    response = _client(recorder).post("/v1/chat/completions", json=BODY)
    tracer_provider.force_flush()
    meter_provider.force_flush()

    assert response.status_code == 200
    assert "/v1/traces" in _Receiver.paths
    assert "/v1/metrics" in _Receiver.paths


def test_off_exports_nothing_for_a_scripted_request(collector: str) -> None:
    recorder = make_recorder("off", collector)

    response = _client(recorder).post("/v1/chat/completions", json=BODY)

    assert response.status_code == 200
    assert isinstance(recorder, NoopRecorder)
    assert _Receiver.paths == []


def test_a_stopped_collector_does_not_fail_the_request_and_the_failure_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Keep the exporter's retry window short so the test does not wait for the default 10 s.
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TIMEOUT", "1")
    recorder, tracer_provider, meter_provider = otlp_recorder(_closed_port_url())

    with caplog.at_level(logging.ERROR):
        response = _client(recorder).post("/v1/chat/completions", json=BODY)
        tracer_provider.force_flush()

    assert response.status_code == 200
    assert "Failed to export spans batch" in caplog.text
