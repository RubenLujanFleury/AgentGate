"""The OpenTelemetry implementation of the Recorder protocol (recorder.py).

This is the only module that imports opentelemetry. Spans nest through the SDK's current
context, so a span opened inside another one becomes its child.
"""

import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager

from opentelemetry import metrics, trace
from opentelemetry.metrics import Counter, Histogram, MeterProvider
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider

from agentgate.observability.recorder import AttributeValue, Span

DEFAULT_SERVICE_NAME = "agentgate"


def build_resource() -> Resource:
    """Resource for traces and metrics. service.name is agentgate unless OTEL_SERVICE_NAME is set.

    ponytail: an explicit service.name would beat the env var inside the SDK, so the default is
    only passed when the env var is unset.
    """
    if os.environ.get("OTEL_SERVICE_NAME"):
        return Resource.create()
    return Resource.create({"service.name": DEFAULT_SERVICE_NAME})


class _OtelSpan:
    def __init__(self, span: trace.Span) -> None:
        self._span = span

    def set_attribute(self, key: str, value: AttributeValue) -> None:
        self._span.set_attribute(key, value)


class OtelRecorder:
    """Writes spans and metrics to the given providers, or the global ones when none are given.

    ponytail: instruments are created on first use, one per name. Fine at gateway scale; a
    fixed set declared up front is the upgrade if names start to multiply.
    """

    def __init__(
        self,
        tracer_provider: TracerProvider | None = None,
        meter_provider: MeterProvider | None = None,
    ) -> None:
        self._tracer = (tracer_provider or trace.get_tracer_provider()).get_tracer("agentgate")
        self._meter = (meter_provider or metrics.get_meter_provider()).get_meter("agentgate")
        self._counters: dict[str, Counter] = {}
        self._histograms: dict[str, Histogram] = {}

    @contextmanager
    def span(
        self, name: str, attributes: Mapping[str, AttributeValue] | None = None
    ) -> Iterator[Span]:
        with self._tracer.start_as_current_span(name, attributes=dict(attributes or {})) as span:
            yield _OtelSpan(span)

    def counter_add(
        self, name: str, value: float = 1, attributes: Mapping[str, AttributeValue] | None = None
    ) -> None:
        if name not in self._counters:
            self._counters[name] = self._meter.create_counter(name)
        self._counters[name].add(value, dict(attributes or {}))

    def histogram_record(
        self, name: str, value: float, attributes: Mapping[str, AttributeValue] | None = None
    ) -> None:
        if name not in self._histograms:
            self._histograms[name] = self._meter.create_histogram(name)
        self._histograms[name].record(value, dict(attributes or {}))
