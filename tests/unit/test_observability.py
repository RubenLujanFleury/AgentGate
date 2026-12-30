"""Specs for the telemetry recorder interface and its no-op implementation."""

import logging

import pytest

from agentgate.observability import NoopRecorder, Recorder, Span, make_recorder
from agentgate.observability.otel import OtelRecorder


def test_noop_recorder_is_a_recorder() -> None:
    recorder: Recorder = NoopRecorder()
    assert isinstance(recorder, NoopRecorder)


def test_noop_span_accepts_attributes_and_nests_without_error() -> None:
    recorder: Recorder = NoopRecorder()

    with recorder.span("request", {"request.id": "req_1", "model": "fake"}) as outer:
        outer.set_attribute("outcome", "ok")
        with recorder.span("backend.call") as inner:
            inner.set_attribute("tokens.input", 12)


def test_noop_span_yields_a_span_and_does_not_swallow_exceptions() -> None:
    recorder: Recorder = NoopRecorder()
    seen: list[Span] = []

    try:
        with recorder.span("request") as span:
            seen.append(span)
            raise RuntimeError("backend failed")
    except RuntimeError as error:
        assert str(error) == "backend failed"
    else:
        raise AssertionError("the no-op span must not hide the exception")

    assert len(seen) == 1


def test_noop_recorder_accepts_metrics() -> None:
    recorder: Recorder = NoopRecorder()

    recorder.counter_add("requests_total", 1, {"outcome": "ok"})
    recorder.histogram_record("time_to_first_token_ms", 41.5, {"model": "fake"})
    recorder.counter_add("requests_total")


def test_make_recorder_off_returns_the_noop_recorder(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        recorder = make_recorder("off")

    assert isinstance(recorder, NoopRecorder)
    assert caplog.text == ""


def test_make_recorder_on_without_an_endpoint_warns_and_records_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        recorder = make_recorder("on")

    assert isinstance(recorder, NoopRecorder)
    assert "OBSERVABILITY=on" in caplog.text
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" in caplog.text


def test_make_recorder_on_with_an_endpoint_wires_the_otel_recorder(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        recorder = make_recorder("on", "http://127.0.0.1:1")

    assert isinstance(recorder, OtelRecorder)
    assert caplog.text == ""


def test_make_recorder_off_with_an_endpoint_still_returns_the_noop_recorder() -> None:
    assert isinstance(make_recorder("off", "http://127.0.0.1:1"), NoopRecorder)
