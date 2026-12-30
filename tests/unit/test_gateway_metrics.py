"""Specs for gateway metrics: what each request adds to the recorder's counters and histograms.

The recorder is a fake that keeps every call, so no OpenTelemetry SDK is needed.
Run: uv run pytest tests/unit/test_gateway_metrics.py -q
"""

from collections.abc import AsyncGenerator, Mapping
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agentgate.api.app import create_app
from agentgate.backends.fake import FakeBackend
from agentgate.config import Settings
from agentgate.core.errors import BackendError
from agentgate.core.stream import ErrorEvent, FinishEvent, StreamEvent, TextDelta, UsageEvent
from agentgate.core.types import Message, Response, TextPart, Usage
from agentgate.observability import AttributeValue, NoopRecorder
from agentgate.observability.gateway_metrics import (
    PLACEHOLDER_MODEL,
    PRICE_TABLE,
    ModelPrice,
    cost_usd,
    price_for,
)

UNKNOWN_MODEL = "unknown"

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
STREAM_BODY: dict[str, Any] = {**BODY, "stream": True}
USAGE = Usage(prompt_tokens=3, completion_tokens=2)


class FakeRecorder:
    """Keeps every counter_add and histogram_record call, in order."""

    def __init__(self) -> None:
        self.counters: list[tuple[str, float, dict[str, AttributeValue]]] = []
        self.histograms: list[tuple[str, float, dict[str, AttributeValue]]] = []

    def span(
        self,
        name: str,
        attributes: Mapping[str, AttributeValue] | None = None,
        *,
        traceparent: str | None = None,
    ) -> Any:
        return NoopRecorder().span(name, attributes, traceparent=traceparent)

    def counter_add(
        self, name: str, value: float = 1, attributes: Mapping[str, AttributeValue] | None = None
    ) -> None:
        self.counters.append((name, value, dict(attributes or {})))

    def histogram_record(
        self, name: str, value: float, attributes: Mapping[str, AttributeValue] | None = None
    ) -> None:
        self.histograms.append((name, value, dict(attributes or {})))


def _total(recorder: FakeRecorder, name: str, **attrs: AttributeValue) -> float:
    return sum(
        value
        for metric, value, seen in recorder.counters
        if metric == name and all(seen.get(k) == v for k, v in attrs.items())
    )


def _observations(recorder: FakeRecorder, name: str) -> list[float]:
    return [value for metric, value, _ in recorder.histograms if metric == name]


def _reply() -> Response:
    return Response(
        id="msg_1",
        model=MODEL,
        created=0,
        message=Message(role="assistant", parts=[TextPart(text="hello")]),
        finish_reason="stop",
        usage=USAGE,
    )


def _client(
    backend: Any, recorder: FakeRecorder, raise_server_exceptions: bool = True
) -> TestClient:
    app = create_app(SETTINGS, backend, served_models=(MODEL,), recorder=recorder)
    return TestClient(app, headers=AUTH, raise_server_exceptions=raise_server_exceptions)


class CrashingBackend:
    """Raises a non-BackendError: a bug, not an upstream failure."""

    name = "crashing"

    async def complete(self, request: Any) -> Response:
        raise RuntimeError("boom")


class MidStreamCrashBackend:
    """Sends one text chunk, then raises a non-BackendError: a bug after the stream opened."""

    name = "crashing-midstream"
    supports_tools = True

    async def complete(self, request: Any) -> Response:
        raise RuntimeError("unused")

    async def stream(self, request: Any) -> AsyncGenerator[StreamEvent, None]:
        yield TextDelta(text="hel")
        raise RuntimeError("boom after first chunk")


def test_successful_request_moves_request_and_token_counters() -> None:
    recorder = FakeRecorder()

    response = _client(FakeBackend(script=[_reply()]), recorder).post(
        "/v1/chat/completions", json=BODY
    )

    assert response.status_code == 200
    assert _total(recorder, "gateway.requests", model=MODEL, **{"http.status_code": 200}) == 1
    assert _total(recorder, "gateway.tokens", **{"token.direction": "input"}) == 3
    assert _total(recorder, "gateway.tokens", **{"token.direction": "output"}) == 2
    assert _total(recorder, "gateway.errors") == 0


def test_latency_and_overhead_histograms_record_one_observation_per_request() -> None:
    recorder = FakeRecorder()
    client = _client(FakeBackend(script=[_reply(), _reply()]), recorder)

    client.post("/v1/chat/completions", json=BODY)
    client.post("/v1/chat/completions", json=BODY)

    latency = _observations(recorder, "gateway.request.duration_ms")
    overhead = _observations(recorder, "gateway.gateway_overhead_ms")
    assert len(latency) == 2
    assert len(overhead) == 2
    assert all(0 <= o <= t for o, t in zip(overhead, latency, strict=True))


def test_cost_counter_moves_by_the_exact_cost_of_the_placeholder_price(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = FakeRecorder()
    # $3 per million input, $15 per million output: 3 input and 2 output tokens cost 39e-6.
    monkeypatch.setitem(PRICE_TABLE, PLACEHOLDER_MODEL, ModelPrice(3.0, 15.0))

    _client(FakeBackend(script=[_reply()]), recorder).post("/v1/chat/completions", json=BODY)

    costs = [value for metric, value, _ in recorder.counters if metric == "gateway.cost_usd"]
    assert costs == [pytest.approx(39e-6)]


def test_backend_error_counts_one_error_of_its_type() -> None:
    recorder = FakeRecorder()
    # A failure with no status is retried twice, so the script needs one error per attempt.
    backend = FakeBackend(script=[BackendError("upstream broke") for _ in range(3)])

    response = _client(backend, recorder).post("/v1/chat/completions", json=BODY)

    assert response.status_code == 502
    assert _total(recorder, "gateway.errors", **{"error.type": "BackendError"}) == 1
    assert _total(recorder, "gateway.requests", **{"http.status_code": 502}) == 1


def test_model_label_keeps_served_names_and_bounds_unserved_ones() -> None:
    recorder = FakeRecorder()
    client = _client(FakeBackend(script=[_reply()]), recorder)

    client.post("/v1/chat/completions", json={**BODY, "model": "random-zzz"})
    client.post("/v1/chat/completions", json=BODY)

    assert _total(recorder, "gateway.requests", model=UNKNOWN_MODEL) == 1
    assert _total(recorder, "gateway.requests", model=MODEL) == 1
    assert all(seen.get("model") != "random-zzz" for _, _, seen in recorder.counters)


def test_unserved_model_counts_404_and_overhead_equals_latency() -> None:
    recorder = FakeRecorder()
    body = {**BODY, "model": "not-served"}

    response = _client(FakeBackend(script=[_reply()]), recorder).post(
        "/v1/chat/completions", json=body
    )

    assert response.status_code == 404
    assert _total(recorder, "gateway.errors", **{"error.type": "ModelUnavailable"}) == 1
    latency = _observations(recorder, "gateway.request.duration_ms")
    overhead = _observations(recorder, "gateway.gateway_overhead_ms")
    assert overhead == latency


def test_streamed_request_records_time_to_first_token_and_one_latency_observation() -> None:
    recorder = FakeRecorder()
    stream: list[StreamEvent] = [
        TextDelta(text="hel"),
        TextDelta(text="lo"),
        UsageEvent(usage=USAGE),
        FinishEvent(finish_reason="stop"),
    ]

    response = _client(FakeBackend(streams=[stream]), recorder).post(
        "/v1/chat/completions", json=STREAM_BODY
    )

    assert response.status_code == 200
    assert len(_observations(recorder, "gateway.time_to_first_token_ms")) == 1
    assert len(_observations(recorder, "gateway.request.duration_ms")) == 1
    assert _total(recorder, "gateway.requests", **{"http.status_code": 200}) == 1
    assert _total(recorder, "gateway.tokens", **{"token.direction": "output"}) == 2


def test_stream_that_fails_after_its_first_chunk_counts_one_error() -> None:
    recorder = FakeRecorder()
    stream: list[StreamEvent] = [TextDelta(text="hel"), ErrorEvent(message="upstream died")]

    response = _client(FakeBackend(streams=[stream]), recorder).post(
        "/v1/chat/completions", json=STREAM_BODY
    )

    assert response.status_code == 200
    assert _total(recorder, "gateway.errors", **{"error.type": "BackendError"}) == 1


def test_stream_that_times_out_after_its_first_chunk_counts_one_backend_timeout() -> None:
    recorder = FakeRecorder()
    stream: list[StreamEvent] = [
        TextDelta(text="hel"),
        ErrorEvent(message="upstream timed out", timeout=True),
    ]

    response = _client(FakeBackend(streams=[stream]), recorder).post(
        "/v1/chat/completions", json=STREAM_BODY
    )

    assert response.status_code == 200
    assert _total(recorder, "gateway.errors") == 1
    assert _total(recorder, "gateway.errors", **{"error.type": "BackendTimeout"}) == 1


def test_unexpected_exception_after_first_chunk_counts_one_internal_error() -> None:
    recorder = FakeRecorder()

    response = _client(
        MidStreamCrashBackend(), recorder, raise_server_exceptions=False
    ).post("/v1/chat/completions", json=STREAM_BODY)

    assert response.status_code == 200
    assert _total(recorder, "gateway.errors") == 1
    assert _total(recorder, "gateway.errors", **{"error.type": "internal"}) == 1


def test_unexpected_exception_returns_500_and_counts_an_internal_error() -> None:
    recorder = FakeRecorder()

    response = _client(CrashingBackend(), recorder, raise_server_exceptions=False).post(
        "/v1/chat/completions", json=BODY
    )

    assert response.status_code == 500
    assert _total(recorder, "gateway.errors", **{"error.type": "internal"}) == 1
    assert _total(recorder, "gateway.requests", **{"http.status_code": 500}) == 1


def test_non_streamed_request_records_no_time_to_first_token() -> None:
    recorder = FakeRecorder()

    _client(FakeBackend(script=[_reply()]), recorder).post("/v1/chat/completions", json=BODY)

    assert _observations(recorder, "gateway.time_to_first_token_ms") == []


def test_cost_is_price_per_million_tokens() -> None:
    price = ModelPrice(input_per_million_usd=3.0, output_per_million_usd=15.0)

    assert cost_usd(price, input_tokens=1_000_000, output_tokens=500_000) == pytest.approx(10.5)


def test_price_table_has_one_placeholder_entry_used_for_every_model() -> None:
    assert list(PRICE_TABLE) == [PLACEHOLDER_MODEL]
    assert price_for("any-model-at-all") is PRICE_TABLE[PLACEHOLDER_MODEL]
