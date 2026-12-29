"""The telemetry recorder interface and the no-op implementation.

Gateway and backend code calls only this module. The OpenTelemetry
implementation is the one place that imports the SDK.
"""

from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from typing import Protocol

AttributeValue = str | int | float | bool


class Span(Protocol):
    def set_attribute(self, key: str, value: AttributeValue) -> None: ...


class Recorder(Protocol):
    def span(
        self, name: str, attributes: Mapping[str, AttributeValue] | None = None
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
        self, name: str, attributes: Mapping[str, AttributeValue] | None = None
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
