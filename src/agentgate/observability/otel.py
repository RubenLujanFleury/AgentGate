"""The OpenTelemetry implementation of the Recorder protocol (recorder.py).

This is the only module that imports opentelemetry. Spans nest through the SDK's current
context, so a span opened inside another one becomes its child.
"""

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager

from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.metrics import Counter, Histogram, MeterProvider
from opentelemetry.sdk.metrics import MeterProvider as SdkMeterProvider
from opentelemetry.sdk.metrics.export import MetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.metrics.view import ExplicitBucketHistogramAggregation, View
from opentelemetry.sdk.resources import OTELResourceDetector, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from agentgate.observability.gateway_metrics import LATENCY, TIME_TO_FIRST_TOKEN
from agentgate.observability.recorder import AttributeValue, Span

DEFAULT_SERVICE_NAME = "agentgate"
_PROPAGATOR = TraceContextTextMapPropagator()


# Explicit bucket bounds in ms. The SDK default stops at 10 s, so slow LLM requests would all
# land in +Inf and the p95 panels would cap at 10 s.
LATENCY_BUCKETS_MS = [100, 250, 500, 1000, 2500, 5000, 10000, 20000, 30000, 60000, 120000, 300000]
TTFT_BUCKETS_MS = [10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000, 30000, 60000, 120000]


def build_meter_provider(
    readers: Sequence[MetricReader], resource: Resource | None = None
) -> SdkMeterProvider:
    views = [
        View(
            instrument_name=LATENCY,
            aggregation=ExplicitBucketHistogramAggregation(LATENCY_BUCKETS_MS),
        ),
        View(
            instrument_name=TIME_TO_FIRST_TOKEN,
            aggregation=ExplicitBucketHistogramAggregation(TTFT_BUCKETS_MS),
        ),
    ]
    return SdkMeterProvider(metric_readers=list(readers), views=views, resource=resource)


def otlp_recorder(endpoint: str) -> tuple["OtelRecorder", TracerProvider, SdkMeterProvider]:
    """A recorder whose spans and metrics go over OTLP/HTTP to the Collector at `endpoint`.

    Export runs on background threads, so a failed export is logged by the SDK and never
    reaches the request. Returns the providers too, so a caller can flush them.
    """
    base = endpoint.rstrip("/")
    resource = build_resource()
    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(f"{base}/v1/traces")))
    meter_provider = build_meter_provider(
        [PeriodicExportingMetricReader(OTLPMetricExporter(f"{base}/v1/metrics"))], resource
    )
    recorder = OtelRecorder(tracer_provider=tracer_provider, meter_provider=meter_provider)
    return recorder, tracer_provider, meter_provider


def build_resource() -> Resource:
    """Resource for traces and metrics.

    service.name precedence: OTEL_SERVICE_NAME, then service.name in OTEL_RESOURCE_ATTRIBUTES,
    then agentgate. Explicit attributes beat detected ones inside the SDK, so the detected
    values are passed on top of the default.
    """
    return Resource.create(
        {"service.name": DEFAULT_SERVICE_NAME, **OTELResourceDetector().detect().attributes}
    )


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
        self,
        name: str,
        attributes: Mapping[str, AttributeValue] | None = None,
        *,
        traceparent: str | None = None,
    ) -> Iterator[Span]:
        # An invalid header extracts to no parent, so the span starts a new trace.
        context = _PROPAGATOR.extract({"traceparent": traceparent}) if traceparent else None
        with self._tracer.start_as_current_span(
            name, context=context, attributes=dict(attributes or {})
        ) as span:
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
