"""Specs for explicit histogram buckets in the OTel recorder (review finding 3).

The SDK default stops at 10000 ms, so a 30 s request would land in +Inf and p95 panels would
cap at 10 s. An in-memory reader stands in for the exporter: it reads the bucket counts.
Run: uv run pytest tests/unit/test_histogram_buckets.py -q
"""

import math

import pytest
from opentelemetry.sdk.metrics.export import HistogramDataPoint, InMemoryMetricReader

from agentgate.observability.gateway_metrics import LATENCY, TIME_TO_FIRST_TOKEN
from agentgate.observability.otel import OtelRecorder, build_meter_provider


def _point(reader: InMemoryMetricReader, name: str) -> HistogramDataPoint:
    data = reader.get_metrics_data()
    assert data is not None
    for resource_metrics in data.resource_metrics:
        for scope_metrics in resource_metrics.scope_metrics:
            for metric in scope_metrics.metrics:
                if metric.name == name:
                    (point,) = metric.data.data_points
                    assert isinstance(point, HistogramDataPoint)
                    return point
    raise AssertionError(f"no metric named {name}")


def _bucket_upper_bound(point: HistogramDataPoint) -> float:
    """The upper bound of the one bucket that holds the recorded value."""
    (index,) = [i for i, count in enumerate(point.bucket_counts) if count]
    bounds = list(point.explicit_bounds)
    return bounds[index] if index < len(bounds) else math.inf


def _record(name: str, value: float) -> HistogramDataPoint:
    reader = InMemoryMetricReader()
    recorder = OtelRecorder(meter_provider=build_meter_provider([reader]))
    recorder.histogram_record(name, value)
    return _point(reader, name)


@pytest.mark.parametrize("name", [LATENCY, TIME_TO_FIRST_TOKEN])
def test_a_30_second_value_lands_in_a_finite_bucket(name: str) -> None:
    assert _bucket_upper_bound(_record(name, 30_000)) < math.inf


def test_latency_buckets_reach_at_least_60_seconds() -> None:
    point = _record(LATENCY, 45_000)
    assert _bucket_upper_bound(point) >= 60_000


def test_time_to_first_token_resolves_sub_second_values() -> None:
    assert _bucket_upper_bound(_record(TIME_TO_FIRST_TOKEN, 40)) <= 100
