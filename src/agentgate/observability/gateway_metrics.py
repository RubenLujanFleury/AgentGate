"""Gateway metrics: what one request adds to the recorder's counters and histograms.

Calls only the `Recorder` protocol (recorder.py), never an SDK. The metric names are what
the dashboards in issue #51 will read, so keep them stable.
"""

from collections.abc import Mapping
from dataclasses import dataclass

from agentgate.observability.recorder import AttributeValue, Recorder

REQUESTS = "gateway.requests"
ERRORS = "gateway.errors"
TOKENS = "gateway.tokens"
COST = "gateway.cost_usd"
LATENCY = "gateway.request.duration_ms"
OVERHEAD = "gateway.gateway_overhead_ms"
TIME_TO_FIRST_TOKEN = "gateway.time_to_first_token_ms"


@dataclass(frozen=True)
class ModelPrice:
    input_per_million_usd: float
    output_per_million_usd: float


# Metric label for a client-sent model name this gateway does not serve. Raw names would let
# a key holder create unlimited metric series.
UNKNOWN_MODEL = "unknown"

PLACEHOLDER_MODEL = "placeholder"
# ponytail: one placeholder entry with zero rates, used for every model, until the model
# registry (with prices) is built. Until then gateway.cost_usd always adds 0.
PRICE_TABLE: dict[str, ModelPrice] = {PLACEHOLDER_MODEL: ModelPrice(0.0, 0.0)}


def price_for(model: str) -> ModelPrice:
    return PRICE_TABLE.get(model, PRICE_TABLE[PLACEHOLDER_MODEL])


def cost_usd(price: ModelPrice, input_tokens: int, output_tokens: int) -> float:
    return (
        input_tokens * price.input_per_million_usd + output_tokens * price.output_per_million_usd
    ) / 1_000_000


@dataclass(frozen=True)
class RequestSample:
    """What the gateway knows about one finished request.

    overhead_ms is the time before the first backend call started. Requests that never reach
    a backend have overhead equal to latency.
    """

    model: str
    status: int
    latency_ms: float
    overhead_ms: float
    ttft_ms: float | None
    input_tokens: int | None
    output_tokens: int | None
    error_type: str | None


def record_request(recorder: Recorder, sample: RequestSample) -> None:
    attrs: Mapping[str, AttributeValue] = {"model": sample.model}
    recorder.counter_add(REQUESTS, 1, {**attrs, "http.status_code": sample.status})
    recorder.histogram_record(LATENCY, sample.latency_ms, attrs)
    recorder.histogram_record(OVERHEAD, sample.overhead_ms, attrs)
    if sample.ttft_ms is not None:
        recorder.histogram_record(TIME_TO_FIRST_TOKEN, sample.ttft_ms, attrs)
    if sample.input_tokens is not None:
        recorder.counter_add(TOKENS, sample.input_tokens, {**attrs, "token.direction": "input"})
    if sample.output_tokens is not None:
        recorder.counter_add(TOKENS, sample.output_tokens, {**attrs, "token.direction": "output"})
    if sample.input_tokens is not None or sample.output_tokens is not None:
        cost = cost_usd(
            price_for(sample.model), sample.input_tokens or 0, sample.output_tokens or 0
        )
        recorder.counter_add(COST, cost, attrs)
    if sample.error_type is not None:
        recorder.counter_add(ERRORS, 1, {"error.type": sample.error_type})
