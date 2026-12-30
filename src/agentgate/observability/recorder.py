"""The telemetry recorder interface and the no-op implementation.

Gateway and backend code calls only this module. The OpenTelemetry
implementation is the one place that imports the SDK.
"""

import logging
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from typing import Protocol

AttributeValue = str | int | float | bool


class Span(Protocol):
    def set_attribute(self, key: str, value: AttributeValue) -> None: ...


class Recorder(Protocol):
    def span(
        self,
        name: str,
        attributes: Mapping[str, AttributeValue] | None = None,
        *,
        traceparent: str | None = None,
    ) -> AbstractContextManager[Span]: ...

    def counter_add(
        self, name: str, value: float = 1, attributes: Mapping[str, AttributeValue] | None = None
    ) -> None: ...

    def histogram_record(
        self, name: str, value: float, attributes: Mapping[str, AttributeValue] | None = None
    ) -> None: ...


class NoopSpan:
    def set_attribute(self, key: str, value: AttributeValue) -> None:
        return None


class NoopRecorder:
    @contextmanager
    def span(
        self,
        name: str,
        attributes: Mapping[str, AttributeValue] | None = None,
        *,
        traceparent: str | None = None,
    ) -> Iterator[Span]:
        yield NoopSpan()

    def counter_add(
        self, name: str, value: float = 1, attributes: Mapping[str, AttributeValue] | None = None
    ) -> None:
        return None

    def histogram_record(
        self, name: str, value: float, attributes: Mapping[str, AttributeValue] | None = None
    ) -> None:
        return None


def make_recorder(mode: str, otlp_endpoint: str | None = None) -> Recorder:
    """The recorder for an OBSERVABILITY setting ("on" or "off") and an OTLP endpoint.

    "off" wires the no-op recorder and exports nothing. "on" with an endpoint wires the
    OpenTelemetry recorder, which exports to the Collector. "on" without an endpoint logs a
    warning and records nothing, so "on" is never silent.
    """
    if mode == "off":
        return NoopRecorder()
    if otlp_endpoint is None:
        logging.getLogger("agentgate.observability").warning(
            "OBSERVABILITY=on, but OTEL_EXPORTER_OTLP_ENDPOINT is not set; recording nothing"
        )
        return NoopRecorder()
    # Imported here: otel.py imports this module for the protocol types.
    from agentgate.observability.otel import otlp_recorder

    recorder, _, _ = otlp_recorder(otlp_endpoint)
    return recorder
