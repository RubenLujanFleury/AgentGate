"""Specs for retry and fallback before the first chunk (issue #27, ADR 0006).

Run: uv run pytest tests/unit/test_retry_fallback.py -q
Backends are the scripted fake, and the adapters over httpx's mock transport. No network calls.
Retry waits are stubbed by tests/conftest.py. A test that checks a wait records it instead.
"""

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from agentgate.api.app import create_app
from agentgate.backends.anthropic import AnthropicBackend
from agentgate.backends.base import Backend
from agentgate.backends.fake import FakeBackend
from agentgate.backends.openai_compat import OpenAICompatBackend
from agentgate.config import Settings
from agentgate.core.errors import BackendError, BackendTimeout, retry_after_seconds
from agentgate.core.stream import (
    ErrorEvent,
    FinishEvent,
    StreamEvent,
    TextDelta,
    UsageEvent,
)
from agentgate.core.types import Message, Request, Response, TextPart, Usage
from agentgate.resilience import retry
from agentgate.storage.ledger import InMemoryLedger, LedgerRow

MODEL = "claude-haiku-5-5"
GATEWAY_KEY = "gw-test-key"
AUTH = {"Authorization": f"Bearer {GATEWAY_KEY}"}
SETTINGS = Settings(
    commit_hash="abc1234",
    database_url="postgresql://unused",
    anthropic_api_key="k",
    gateway_api_key=GATEWAY_KEY,
)
STREAM_BODY: dict[str, Any] = {
    "model": MODEL,
    "messages": [{"role": "user", "content": "hi"}],
    "stream": True,
}
PLAIN_BODY: dict[str, Any] = {**STREAM_BODY, "stream": False}
TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
        },
    }
]
REQUEST = Request(model=MODEL, messages=[Message(role="user", parts=[TextPart(text="hi")])])
GOOD: list[StreamEvent] = [
    TextDelta(text="hel"),
    TextDelta(text="lo"),
    FinishEvent(finish_reason="stop"),
]


def down(status: int | None = 503, retry_after: float | None = None) -> BackendError:
    return BackendError("upstream failed", status_code=status, retry_after=retry_after)


def _reply() -> Response:
    return Response(
        id="msg_1",
        model=MODEL,
        created=0,
        message=Message(role="assistant", parts=[TextPart(text="hello")]),
        finish_reason="stop",
        usage=Usage(prompt_tokens=3, completion_tokens=2),
    )


def _client(
    primary: Backend, fallback: Backend | None = None, ledger: InMemoryLedger | None = None
) -> TestClient:
    app = create_app(
        SETTINGS,
        primary,
        served_models=(MODEL,),
        ledger=ledger or InMemoryLedger(),
        fallback=fallback,
    )
    return TestClient(app, headers=AUTH)


def _content(response: Any) -> str:
    """The streamed text, joined from the content deltas of a clean stream."""
    *chunks, done = response.text.split("\n\n")
    assert done == ""
    assert response.text.endswith("data: [DONE]\n\n")
    texts = [json.loads(c.removeprefix("data: "))["choices"][0]["delta"] for c in chunks[:-1]]
    return "".join(delta.get("content") or "" for delta in texts)


def _record_waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    waits: list[float] = []

    async def record(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(retry, "_pause", record)
    return waits


# --- before the first chunk: streamed ---


def test_a_failure_before_the_first_chunk_is_retried_into_a_clean_stream() -> None:
    backend = FakeBackend(streams=[down(503), GOOD])

    response = _client(backend).post("/v1/chat/completions", json=STREAM_BODY)

    assert response.status_code == 200
    assert _content(response) == "hello"
    assert backend.streams == []


def test_retry_limit_returns_the_last_upstream_status_as_json() -> None:
    # Four scripted failures, three attempts: the last status is 503, and 504 is never opened.
    backend = FakeBackend(streams=[down(500), down(502), down(503), down(504)])

    response = _client(backend).post("/v1/chat/completions", json=STREAM_BODY)

    assert response.status_code == 503
    assert response.headers["content-type"] == "application/json"
    assert response.json()["error"]["type"] == "api_error"
    assert len(backend.streams) == 1


def test_a_failure_without_retry_after_waits_one_second(monkeypatch: pytest.MonkeyPatch) -> None:
    waits = _record_waits(monkeypatch)
    backend = FakeBackend(streams=[down(503), GOOD])

    _client(backend).post("/v1/chat/completions", json=STREAM_BODY)

    assert waits == [1.0]


def test_a_429_with_retry_after_waits_that_long_before_the_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits = _record_waits(monkeypatch)
    backend = FakeBackend(streams=[down(429, retry_after=2), GOOD])

    response = _client(backend).post("/v1/chat/completions", json=STREAM_BODY)

    assert _content(response) == "hello"
    assert waits == [2.0]


def test_a_retry_after_longer_than_the_budget_stops_retrying(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits = _record_waits(monkeypatch)
    backend = FakeBackend(streams=[down(429, retry_after=retry.RETRY_BUDGET_SECONDS + 1), GOOD])

    response = _client(backend).post("/v1/chat/completions", json=STREAM_BODY)

    assert response.status_code == 429
    assert waits == []
    assert len(backend.streams) == 1  # the retry was never opened


def test_a_failure_with_no_status_is_retried() -> None:
    backend = FakeBackend(streams=[BackendError("connection reset"), GOOD])

    response = _client(backend).post("/v1/chat/completions", json=STREAM_BODY)

    assert _content(response) == "hello"


def test_an_error_event_before_the_first_chunk_is_retried() -> None:
    backend = FakeBackend(streams=[[ErrorEvent(message="broke at once")], GOOD])

    response = _client(backend).post("/v1/chat/completions", json=STREAM_BODY)

    assert _content(response) == "hello"


def test_a_client_error_is_not_retried() -> None:
    backend = FakeBackend(streams=[down(401), GOOD])

    response = _client(backend).post("/v1/chat/completions", json=STREAM_BODY)

    assert response.status_code == 401
    assert len(backend.streams) == 1


def test_a_failure_after_the_first_chunk_is_never_retried() -> None:
    backend = FakeBackend(
        streams=[[TextDelta(text="hel"), ErrorEvent(message="upstream broke")], GOOD]
    )

    response = _client(backend).post("/v1/chat/completions", json=STREAM_BODY)

    assert response.status_code == 200
    assert "data: [DONE]" not in response.text
    assert response.text.count('"content":"hel"') == 1
    assert len(backend.streams) == 1  # the second scripted stream was never opened


# --- before the first chunk: not streamed ---


def test_a_failure_of_a_plain_call_is_retried() -> None:
    backend = FakeBackend(script=[down(503), _reply()])

    response = _client(backend).post("/v1/chat/completions", json=PLAIN_BODY)

    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "hello"


def test_retry_limit_on_a_plain_call_returns_the_last_status() -> None:
    backend = FakeBackend(script=[down(500), down(502), down(503), down(504), _reply()])

    response = _client(backend).post("/v1/chat/completions", json=PLAIN_BODY)

    assert response.status_code == 503
    assert len(backend.script) == 2


def test_a_429_on_a_plain_call_is_retried() -> None:
    backend = FakeBackend(script=[down(429), _reply()])

    response = _client(backend).post("/v1/chat/completions", json=PLAIN_BODY)

    assert response.status_code == 200
    assert backend.script == []


# --- timeouts: never retried, never failed over ---


BACKEND_TIMEOUT_BODY = {
    "error": {"message": "The backend timed out.", "type": "api_error", "code": "backend_timeout"}
}
TIMEOUT_ERRORS: list[type[httpx.TimeoutException]] = [
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.ReadTimeout,
    httpx.WriteTimeout,
]


def test_a_timeout_on_a_plain_call_is_not_retried_or_failed_over() -> None:
    primary = FakeBackend(script=[BackendTimeout("timed out"), _reply(), _reply()], name="primary")
    fallback = FakeBackend(script=[_reply()], name="fallback")

    response = _client(primary, fallback).post("/v1/chat/completions", json=PLAIN_BODY)

    assert response.status_code == 504
    assert response.json() == BACKEND_TIMEOUT_BODY
    assert len(primary.script) == 2  # one upstream call, so two replies are left
    assert len(fallback.script) == 1  # the fallback was never called


def test_a_timeout_before_the_first_chunk_is_not_retried_or_failed_over() -> None:
    primary = FakeBackend(streams=[BackendTimeout("timed out"), GOOD], name="primary")
    fallback = FakeBackend(streams=[GOOD], name="fallback")

    response = _client(primary, fallback).post("/v1/chat/completions", json=STREAM_BODY)

    assert response.status_code == 504
    assert response.json() == BACKEND_TIMEOUT_BODY
    assert len(primary.streams) == 1  # one upstream call
    assert len(fallback.streams) == 1  # the fallback was never called


def test_a_timeout_event_before_the_first_chunk_is_not_retried() -> None:
    primary = FakeBackend(streams=[[ErrorEvent(message="timed out", timeout=True)], GOOD])

    response = _client(primary).post("/v1/chat/completions", json=STREAM_BODY)

    assert response.status_code == 504
    assert response.json() == BACKEND_TIMEOUT_BODY
    assert len(primary.streams) == 1


# --- fallback ---


def test_fallback_answers_when_the_primary_keeps_failing() -> None:
    primary = FakeBackend(streams=[down(503), down(503), down(503)], name="primary")
    fallback = FakeBackend(streams=[GOOD], name="fallback")
    ledger = InMemoryLedger()

    response = _client(primary, fallback, ledger).post("/v1/chat/completions", json=STREAM_BODY)

    assert response.status_code == 200
    assert _content(response) == "hello"
    assert [(row.backend, row.status, row.fallback_used) for row in ledger.rows] == [
        ("fallback", 200, True)
    ]


def test_a_request_the_primary_answers_on_retry_does_not_use_the_fallback() -> None:
    primary = FakeBackend(streams=[down(503), GOOD], name="primary")
    fallback = FakeBackend(streams=[GOOD], name="fallback")
    ledger = InMemoryLedger()

    _client(primary, fallback, ledger).post("/v1/chat/completions", json=STREAM_BODY)

    assert [(row.backend, row.fallback_used) for row in ledger.rows] == [("primary", False)]
    assert len(fallback.streams) == 1


def test_fallback_is_skipped_when_it_cannot_take_the_request_tools() -> None:
    primary = FakeBackend(streams=[down(503), down(503), down(503)])
    fallback = FakeBackend(streams=[GOOD], supports_tools=False)

    response = _client(primary, fallback).post(
        "/v1/chat/completions", json={**STREAM_BODY, "tools": TOOLS}
    )

    assert response.status_code == 503
    assert len(fallback.streams) == 1  # never opened


def test_fallback_is_not_used_for_a_client_error() -> None:
    primary = FakeBackend(streams=[down(401)])
    fallback = FakeBackend(streams=[GOOD])

    response = _client(primary, fallback).post("/v1/chat/completions", json=STREAM_BODY)

    assert response.status_code == 401
    assert len(fallback.streams) == 1


def test_fallback_is_never_used_after_the_first_chunk() -> None:
    primary = FakeBackend(streams=[[TextDelta(text="hel"), ErrorEvent(message="cut")]])
    fallback = FakeBackend(streams=[GOOD])

    response = _client(primary, fallback).post("/v1/chat/completions", json=STREAM_BODY)

    assert response.status_code == 200
    assert len(fallback.streams) == 1


def test_a_non_retryable_fallback_error_leaves_the_primary_error_to_the_client() -> None:
    primary = FakeBackend(streams=[down(503), down(503), down(503)], name="primary")
    fallback = FakeBackend(
        streams=[BackendError("fallback refused", status_code=401)], name="fallback"
    )

    response = _client(primary, fallback).post("/v1/chat/completions", json=STREAM_BODY)

    assert response.status_code == 503
    assert response.json()["error"]["message"] == "upstream failed"
    assert fallback.streams == []  # the fallback ran once and its error was not sent


def test_a_fallback_that_keeps_failing_also_leaves_the_primary_error_to_the_client() -> None:
    primary = FakeBackend(streams=[down(500), down(500), down(500)], name="primary")
    fallback = FakeBackend(streams=[down(502), down(502), down(502)], name="fallback")

    response = _client(primary, fallback).post("/v1/chat/completions", json=STREAM_BODY)

    assert response.status_code == 500
    assert len(fallback.streams) == 0


def test_a_failed_fallback_row_names_the_fallback_with_the_primary_status() -> None:
    primary = FakeBackend(streams=[down(500) for _ in range(3)], name="primary")
    fallback = FakeBackend(streams=[down(502) for _ in range(3)], name="fallback")
    ledger = InMemoryLedger()

    response = _client(primary, fallback, ledger).post("/v1/chat/completions", json=STREAM_BODY)

    assert response.status_code == 500
    # The fallback was tried and billed, so the row names it. The status is the client's.
    assert [(r.backend, r.fallback_used, r.status) for r in ledger.rows] == [
        ("fallback", True, 500)
    ]


def test_fallback_answers_a_plain_call_when_the_primary_keeps_failing() -> None:
    primary = FakeBackend(script=[down(500), down(500), down(500)], name="primary")
    fallback = FakeBackend(script=[_reply()], name="fallback")
    ledger = InMemoryLedger()

    response = _client(primary, fallback, ledger).post("/v1/chat/completions", json=PLAIN_BODY)

    assert response.status_code == 200
    assert [(row.backend, row.fallback_used) for row in ledger.rows] == [("fallback", True)]


# --- ledger: usage is summed over every attempt ---


def _usage(prompt: int, completion: int) -> UsageEvent:
    return UsageEvent(usage=Usage(prompt_tokens=prompt, completion_tokens=completion))


def _failed_with_usage(prompt: int, completion: int) -> list[StreamEvent]:
    return [_usage(prompt, completion), ErrorEvent(message="broke at once")]


def test_usage_from_two_attempts_is_summed_into_one_row() -> None:
    primary = FakeBackend(
        streams=[
            _failed_with_usage(10, 5),
            [_usage(7, 2), TextDelta(text="hi"), FinishEvent(finish_reason="stop")],
        ]
    )
    ledger = InMemoryLedger()

    _client(primary, ledger=ledger).post("/v1/chat/completions", json=STREAM_BODY)

    assert [(r.input_tokens, r.output_tokens) for r in ledger.rows] == [(17, 7)]


def test_usage_from_a_failed_attempt_and_a_successful_fallback_are_both_counted() -> None:
    primary = FakeBackend(streams=[_failed_with_usage(10, 5) for _ in range(3)], name="primary")
    fallback = FakeBackend(
        streams=[[_usage(3, 2), TextDelta(text="hi"), FinishEvent(finish_reason="stop")]],
        name="fallback",
    )
    ledger = InMemoryLedger()

    _client(primary, fallback, ledger).post("/v1/chat/completions", json=STREAM_BODY)

    assert [(r.backend, r.fallback_used, r.input_tokens, r.output_tokens) for r in ledger.rows] == [
        ("fallback", True, 33, 17)
    ]


def test_usage_of_a_failed_attempt_is_kept_when_the_fallback_reports_none() -> None:
    primary = FakeBackend(streams=[_failed_with_usage(10, 5) for _ in range(3)], name="primary")
    fallback = FakeBackend(
        streams=[[TextDelta(text="hi"), FinishEvent(finish_reason="stop")]], name="fallback"
    )
    ledger = InMemoryLedger()

    _client(primary, fallback, ledger).post("/v1/chat/completions", json=STREAM_BODY)

    assert [(r.backend, r.input_tokens, r.output_tokens) for r in ledger.rows] == [
        ("fallback", 30, 15)
    ]


def test_an_attempt_that_reports_no_usage_adds_nothing() -> None:
    primary = FakeBackend(
        streams=[
            [ErrorEvent(message="broke at once")],
            [_usage(4, 1), TextDelta(text="hi"), FinishEvent(finish_reason="stop")],
        ]
    )
    ledger = InMemoryLedger()

    _client(primary, ledger=ledger).post("/v1/chat/completions", json=STREAM_BODY)

    assert [(r.input_tokens, r.output_tokens) for r in ledger.rows] == [(4, 1)]


# --- usage of a plain reply the gateway cannot use ---

# Each reply reports usage (10 in, 5 out) but has no content the gateway can read.
UNUSABLE_REPLY: dict[str, dict[str, Any]] = {
    "openai_compat": {"id": "c1", "usage": {"prompt_tokens": 10, "completion_tokens": 5}},
    "anthropic": {"id": "msg_1", "usage": {"input_tokens": 10, "output_tokens": 5}},
}
GOOD_REPLY: dict[str, dict[str, Any]] = {
    "openai_compat": {
        "id": "c2",
        "choices": [{"message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2},
    },
    "anthropic": {
        "id": "msg_2",
        "content": [{"type": "text", "text": "hi"}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 3, "output_tokens": 2},
    },
}


@pytest.mark.parametrize("name", ["anthropic", "openai_compat"])
def test_usage_of_an_unusable_200_is_added_to_the_row(name: str) -> None:
    replies = iter([UNUSABLE_REPLY[name], GOOD_REPLY[name]])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=next(replies))

    ledger = InMemoryLedger()

    response = _client(_adapter(name, handler), ledger=ledger).post(
        "/v1/chat/completions", json=PLAIN_BODY
    )

    assert response.status_code == 200
    assert [(r.input_tokens, r.output_tokens) for r in ledger.rows] == [(13, 7)]


# --- usage before a cancel, before the first content event ---


class _UsageThenStall:
    """A backend that reports usage, then waits. It never sends content."""

    name = "stalled"
    supports_tools = True

    def __init__(self) -> None:
        self.reported = asyncio.Event()

    async def complete(self, request: Request) -> Response:
        raise NotImplementedError

    def stream(self, request: Request) -> AsyncGenerator[StreamEvent, None]:
        return self._events()

    async def _events(self) -> AsyncGenerator[StreamEvent, None]:
        yield _usage(10, 5)
        self.reported.set()
        await asyncio.Event().wait()  # the request is cancelled here
        yield TextDelta(text="never sent")


async def _cancel_after_usage() -> list[LedgerRow]:
    ledger = InMemoryLedger()
    backend = _UsageThenStall()
    app = create_app(SETTINGS, backend, served_models=(MODEL,), ledger=ledger)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        call = asyncio.create_task(c.post("/v1/chat/completions", json=STREAM_BODY, headers=AUTH))
        await backend.reported.wait()
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
    return ledger.rows


def test_usage_reported_before_a_cancel_is_recorded() -> None:
    rows = asyncio.run(_cancel_after_usage())

    assert [(r.input_tokens, r.output_tokens) for r in rows] == [(10, 5)]


# --- adapters pass Retry-After through ---


def test_anthropic_429_carries_its_retry_after() -> None:
    transport = httpx.MockTransport(
        lambda _: httpx.Response(429, headers={"retry-after": "3"}, json={"type": "error"})
    )
    backend = AnthropicBackend(api_key="k", client=httpx.AsyncClient(transport=transport))

    with pytest.raises(BackendError) as info:
        asyncio.run(backend.complete(REQUEST))

    assert (info.value.status_code, info.value.retry_after) == (429, 3.0)


def test_anthropic_stream_refusal_carries_its_retry_after() -> None:
    transport = httpx.MockTransport(
        lambda _: httpx.Response(429, headers={"retry-after": "4"}, json={"type": "error"})
    )
    backend = AnthropicBackend(api_key="k", client=httpx.AsyncClient(transport=transport))

    async def open_stream() -> None:
        async for _ in backend.stream(REQUEST):
            pass

    with pytest.raises(BackendError) as info:
        asyncio.run(open_stream())

    assert info.value.retry_after == 4.0


def test_openai_compat_stream_refusal_carries_its_retry_after() -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(429, headers={"retry-after": "6"}))
    backend = OpenAICompatBackend(
        base_url="http://upstream.test/v1", client=httpx.AsyncClient(transport=transport)
    )

    async def open_stream() -> None:
        async for _ in backend.stream(REQUEST):
            pass

    with pytest.raises(BackendError) as info:
        asyncio.run(open_stream())

    assert info.value.retry_after == 6.0


def test_openai_compat_429_carries_its_retry_after() -> None:
    transport = httpx.MockTransport(
        lambda _: httpx.Response(429, headers={"retry-after": "5"}, json={"error": {}})
    )
    backend = OpenAICompatBackend(
        base_url="http://upstream.test/v1", client=httpx.AsyncClient(transport=transport)
    )

    with pytest.raises(BackendError) as info:
        asyncio.run(backend.complete(REQUEST))

    assert info.value.retry_after == 5.0


@pytest.mark.parametrize(
    ("header", "seconds"),
    [("7", 7.0), ("0", 0.0), (" 2 ", 2.0), (None, None), ("", None), ("soon", None)],
)
def test_retry_after_reads_only_the_seconds_form(header: str | None, seconds: float | None) -> None:
    assert retry_after_seconds(header) == seconds


def test_retry_after_as_a_date_is_not_read() -> None:
    assert retry_after_seconds("Wed, 21 Oct 2026 07:28:00 GMT") is None


# --- adapters classify a timeout as BackendTimeout ---


def _raise_timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("stalled", request=request)


class _StallsAfterHeaders(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        raise httpx.ReadTimeout("stalled")
        yield b""  # makes this an async generator


def _stalls_after_headers(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, stream=_StallsAfterHeaders())


def _adapter(
    name: str, handler: Callable[[httpx.Request], httpx.Response]
) -> AnthropicBackend | OpenAICompatBackend:
    transport = httpx.MockTransport(handler)
    if name == "anthropic":
        return AnthropicBackend(api_key="k", client=httpx.AsyncClient(transport=transport))
    return OpenAICompatBackend(
        base_url="http://upstream.test/v1", client=httpx.AsyncClient(transport=transport)
    )


@pytest.mark.parametrize("error", TIMEOUT_ERRORS)
def test_a_plain_upstream_timeout_of_any_kind_returns_504_backend_timeout(
    error: type[httpx.TimeoutException],
) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise error("timed out", request=request)

    primary = _adapter("anthropic", handler)
    fallback = FakeBackend(script=[_reply()], name="fallback")
    ledger = InMemoryLedger()

    response = _client(primary, fallback, ledger).post("/v1/chat/completions", json=PLAIN_BODY)

    assert response.status_code == 504
    assert response.json() == BACKEND_TIMEOUT_BODY
    assert calls == 1  # one upstream call
    assert len(fallback.script) == 1  # the fallback was never called
    assert [row.status for row in ledger.rows] == [504]


@pytest.mark.parametrize("error", TIMEOUT_ERRORS)
def test_a_streamed_upstream_timeout_of_any_kind_returns_504_backend_timeout(
    error: type[httpx.TimeoutException],
) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise error("timed out", request=request)

    primary = _adapter("anthropic", handler)
    fallback = FakeBackend(streams=[GOOD], name="fallback")
    ledger = InMemoryLedger()

    response = _client(primary, fallback, ledger).post("/v1/chat/completions", json=STREAM_BODY)

    assert response.status_code == 504
    assert response.json() == BACKEND_TIMEOUT_BODY
    assert calls == 1  # one upstream call
    assert len(fallback.streams) == 1  # the fallback was never called
    assert [row.status for row in ledger.rows] == [504]


@pytest.mark.parametrize("name", ["anthropic", "openai_compat"])
def test_a_timeout_on_a_plain_call_is_a_backend_timeout(name: str) -> None:
    with pytest.raises(BackendTimeout):
        asyncio.run(_adapter(name, _raise_timeout).complete(REQUEST))


@pytest.mark.parametrize("name", ["anthropic", "openai_compat"])
def test_a_timeout_before_the_headers_is_a_backend_timeout(name: str) -> None:
    async def open_stream() -> None:
        async for _ in _adapter(name, _raise_timeout).stream(REQUEST):
            pass

    with pytest.raises(BackendTimeout):
        asyncio.run(open_stream())


@pytest.mark.parametrize("name", ["anthropic", "openai_compat"])
def test_a_stall_after_the_headers_is_an_error_event_marked_as_a_timeout(name: str) -> None:
    async def collect() -> list[StreamEvent]:
        return [event async for event in _adapter(name, _stalls_after_headers).stream(REQUEST)]

    events = asyncio.run(collect())

    assert len(events) == 1
    assert isinstance(events[0], ErrorEvent)
    assert events[0].timeout is True
