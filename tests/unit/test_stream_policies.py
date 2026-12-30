"""Specs for stream failure, cancel, and partial-usage policies (issue #18).

Run: uv run pytest tests/unit/test_stream_policies.py -q
Backends are the scripted fake. No network calls. A client disconnect is driven through a raw
ASGI call, because TestClient cannot leave in the middle of a body.
"""

import asyncio
import json
import logging
from collections.abc import MutableMapping
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentgate.api.app import create_app
from agentgate.api.openai import streaming
from agentgate.api.openai.routes import _ReplyBuilder, _Tap
from agentgate.api.openai.streaming import chat_completion_sse
from agentgate.backends.anthropic import AnthropicBackend
from agentgate.backends.base import Backend
from agentgate.backends.fake import FakeBackend
from agentgate.config import Settings
from agentgate.core.stream import ErrorEvent, FinishEvent, StreamEvent, TextDelta, UsageEvent
from agentgate.core.types import Message, Request, TextPart, Usage
from agentgate.storage.ledger import InMemoryLedger, LedgerRow

MODEL = "claude-haiku-5-5"
GATEWAY_KEY = "gw-test-key"
SETTINGS = Settings(
    commit_hash="abc1234",
    database_url="postgresql://unused",
    anthropic_api_key="k",
    gateway_api_key=GATEWAY_KEY,
)
BODY: dict[str, Any] = {
    "model": MODEL,
    "messages": [{"role": "user", "content": "hi"}],
    "stream": True,
}
REQUEST = Request(model=MODEL, messages=[Message(role="user", parts=[TextPart(text="hi")])])
STOP = FinishEvent(finish_reason="stop")
USAGE = UsageEvent(usage=Usage(prompt_tokens=3, completion_tokens=2))
LONG_STREAM: list[StreamEvent] = [*(TextDelta(text="x") for _ in range(200)), STOP]


class _SlowLedger(InMemoryLedger):
    async def record(self, row: LedgerRow) -> None:
        await asyncio.sleep(0.01)
        await super().record(row)


class _BrokenLedger(InMemoryLedger):
    async def record(self, row: LedgerRow) -> None:
        raise RuntimeError("database is down")


def _app(backend: Backend, ledger: InMemoryLedger) -> FastAPI:
    return create_app(SETTINGS, backend, served_models=(MODEL,), ledger=ledger)


def _client(backend: FakeBackend, ledger: InMemoryLedger) -> TestClient:
    return TestClient(_app(backend, ledger), headers={"Authorization": f"Bearer {GATEWAY_KEY}"})


def _asgi_post(
    app: FastAPI,
    body: dict[str, Any],
    disconnect_at: int | None = None,
    stall_at: int | None = None,
) -> list[MutableMapping[str, Any]]:
    """POST over raw ASGI. The client leaves once body chunk `disconnect_at` is sent (1 = role).

    With `stall_at`, the client stays connected but its send never returns from body chunk
    `stall_at` on. The spec version is 2.3, the one uvicorn sends, so Starlette cancels the body
    on disconnect. Returns the messages the app sent.
    """
    sent: list[MutableMapping[str, Any]] = []
    gone = asyncio.Event()
    asked = False
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/chat/completions",
        "raw_path": b"/v1/chat/completions",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"authorization", f"Bearer {GATEWAY_KEY}".encode()),
            (b"content-type", b"application/json"),
        ],
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
    }

    async def receive() -> dict[str, Any]:
        nonlocal asked
        if not asked:
            asked = True
            return {"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message: MutableMapping[str, Any]) -> None:
        sent.append(message)
        bodies = sum(1 for m in sent if m["type"] == "http.response.body" and m["body"])
        if disconnect_at is not None and bodies == disconnect_at:
            gone.set()
        if stall_at is not None and bodies == stall_at:
            await asyncio.Event().wait()  # the client never reads again

    asyncio.run(asyncio.wait_for(app(scope, receive, send), timeout=5))
    return sent


def _payloads(text: str) -> list[str]:
    """The data payload of each SSE event, with the final [DONE] included if sent."""
    return [event.removeprefix("data: ") for event in text.split("\n\n") if event]


# --- client disconnect ---


@pytest.mark.parametrize("disconnect_at", [1, 3])
def test_disconnect_cancels_upstream_and_writes_one_partial_row(disconnect_at: int) -> None:
    ledger = InMemoryLedger()
    backend = FakeBackend(streams=[list(LONG_STREAM)])

    _asgi_post(_app(backend, ledger), BODY, disconnect_at=disconnect_at)

    assert backend.cut_short == 1
    assert [(row.status, row.partial) for row in ledger.rows] == [(499, True)]


def test_disconnect_at_the_first_chunk_still_writes_a_row_when_the_ledger_write_yields() -> None:
    ledger = _SlowLedger()
    backend = FakeBackend(streams=[list(LONG_STREAM)])

    _asgi_post(_app(backend, ledger), BODY, disconnect_at=1)

    assert [row.status for row in ledger.rows] == [499]


@pytest.mark.parametrize("disconnect_at", [2, 3])
def test_disconnect_racing_an_upstream_error_records_one_terminal_state(disconnect_at: int) -> None:
    ledger = InMemoryLedger()
    script: list[StreamEvent] = [TextDelta(text="a"), ErrorEvent(message="boom")]
    backend = FakeBackend(streams=[script])

    _asgi_post(_app(backend, ledger), BODY, disconnect_at=disconnect_at)

    assert len(ledger.rows) == 1


def _anthropic_sse(*events: dict[str, Any]) -> bytes:
    return b"".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events)


def test_anthropic_disconnect_records_the_tokens_seen_so_far() -> None:
    # A reply cut before message_delta: message_start is the only count upstream sent.
    sse = _anthropic_sse(
        {
            "type": "message_start",
            "message": {"id": "msg_1", "usage": {"input_tokens": 472, "output_tokens": 2}},
        },
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        *(
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": t}}
            for t in "abc"
        ),
    )
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200, content=sse, headers={"content-type": "text/event-stream"}
            )
        )
    )
    backend = AnthropicBackend(api_key="k", client=client)
    ledger = InMemoryLedger()

    _asgi_post(_app(backend, ledger), BODY, disconnect_at=1)

    row = ledger.rows[0]
    assert (row.status, row.partial) == (499, True)
    assert (row.input_tokens, row.output_tokens) == (472, 2)


def test_stalled_client_is_cut_and_writes_one_partial_row(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # The response's send is bounded by the same stall limit, shortened here for speed.
    monkeypatch.setattr(streaming, "SEND_STALL_SECONDS", 0.05)
    ledger = InMemoryLedger()
    backend = FakeBackend(streams=[[*(TextDelta(text="x") for _ in range(1000)), STOP]])

    with caplog.at_level(logging.WARNING, logger="agentgate.stream"):
        _asgi_post(_app(backend, ledger), BODY, stall_at=2)

    assert backend.cut_short == 1
    assert [(row.status, row.partial) for row in ledger.rows] == [(499, True)]
    # The stall warning names the request, as the other stream log lines do.
    assert f"chatcmpl-{ledger.rows[0].request_id}" in caplog.text


def test_stalled_client_row_has_outcome_error_and_logs_agent_timed_out(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(streaming, "SEND_STALL_SECONDS", 0.05)
    ledger = InMemoryLedger()
    backend = FakeBackend(streams=[[*(TextDelta(text="x") for _ in range(1000)), STOP]])

    with caplog.at_level(logging.WARNING, logger="agentgate.stream"):
        _asgi_post(_app(backend, ledger), BODY, stall_at=2)

    assert [(row.status, row.partial, row.outcome) for row in ledger.rows] == [(499, True, "error")]
    timed_out = [
        record
        for record in caplog.records
        if record.levelno >= logging.WARNING and "agent timed out" in record.getMessage()
    ]
    assert len(timed_out) == 1


def test_plain_disconnect_keeps_status_499_and_writes_no_outcome(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ledger = InMemoryLedger()
    backend = FakeBackend(streams=[list(LONG_STREAM)])

    with caplog.at_level(logging.WARNING, logger="agentgate.stream"):
        _asgi_post(_app(backend, ledger), BODY, disconnect_at=1)

    assert [(row.status, row.outcome) for row in ledger.rows] == [(499, None)]
    assert "agent timed out" not in caplog.text


def test_is_disconnected_stops_the_stream_and_cancels_upstream() -> None:
    backend = FakeBackend(streams=[list(LONG_STREAM)])
    ends: list[tuple[int, bool]] = []
    checks = 0

    async def gone() -> bool:
        nonlocal checks
        checks += 1
        return checks > 1

    async def on_end(
        status: int, usage: Usage | None, partial: bool, outcome: str | None, failure: str | None
    ) -> None:
        ends.append((status, partial))

    async def run() -> list[str]:
        events = backend.stream(REQUEST)
        first = await anext(events)
        out = chat_completion_sse(
            [first],
            events,
            completion_id="chatcmpl-x",
            model=MODEL,
            include_usage=False,
            on_end=on_end,
            is_disconnected=gone,
        )
        return [chunk async for chunk in out]

    chunks = asyncio.run(run())

    assert len(chunks) == 2  # the role chunk and the first text chunk, then nothing
    assert backend.cut_short == 1
    assert ends == [(499, True)]


def test_disconnect_before_the_head_events_are_used_up_closes_upstream() -> None:
    # The caller read two events before the client left, and the writer never reached them.
    # The upstream stream must still be closed: its generator has not started, so only aclose() on
    # the stream itself reaches it.
    backend = FakeBackend(streams=[list(LONG_STREAM)])

    async def gone() -> bool:
        return True

    async def on_end(
        status: int, usage: Usage | None, partial: bool, outcome: str | None, failure: str | None
    ) -> None:
        pass

    async def run() -> int:
        events = backend.stream(REQUEST)
        head = [await anext(events), await anext(events)]
        out = chat_completion_sse(
            head,
            _Tap(events, _ReplyBuilder()),
            completion_id="chatcmpl-x",
            model=MODEL,
            include_usage=False,
            on_end=on_end,
            is_disconnected=gone,
        )
        [chunk async for chunk in out]
        # Read while `events` is still referenced: garbage collection would also close it, later.
        return backend.cut_short

    assert asyncio.run(run()) == 1


# --- mid-stream failure ---


def test_failure_after_three_chunks_keeps_them_then_an_error_and_no_done() -> None:
    ledger = InMemoryLedger()
    backend = FakeBackend(
        streams=[
            [
                TextDelta(text="a"),
                TextDelta(text="b"),
                TextDelta(text="c"),
                ErrorEvent(message="upstream broke"),
            ]
        ]
    )

    response = _client(backend, ledger).post("/v1/chat/completions", json=BODY)

    payloads = _payloads(response.text)
    assert "data: [DONE]" not in response.text
    contents = [json.loads(p)["choices"][0]["delta"].get("content") for p in payloads[1:4]]
    assert contents == ["a", "b", "c"]
    assert json.loads(payloads[-1]) == {
        "error": {"message": "upstream broke", "type": "api_error", "code": None}
    }
    assert [(row.status, row.partial) for row in ledger.rows] == [(502, True)]


def test_no_retry_after_the_first_chunk() -> None:
    backend = FakeBackend(
        streams=[
            [TextDelta(text="a"), ErrorEvent(message="boom")],
            [TextDelta(text="retry"), STOP],
        ]
    )

    _client(backend, InMemoryLedger()).post("/v1/chat/completions", json=BODY)

    assert len(backend.streams) == 1  # the second scripted stream was never opened


def test_cut_off_stream_records_the_tokens_seen_so_far_and_partial() -> None:
    ledger = InMemoryLedger()
    backend = FakeBackend(streams=[[TextDelta(text="a"), USAGE, ErrorEvent(message="cut")]])

    _client(backend, ledger).post("/v1/chat/completions", json=BODY)

    row = ledger.rows[0]
    assert (row.status, row.partial) == (502, True)
    assert (row.input_tokens, row.output_tokens) == (3, 2)


def test_stream_that_ends_without_a_finish_is_a_partial_row() -> None:
    ledger = InMemoryLedger()

    _client(FakeBackend(streams=[[TextDelta(text="a")]]), ledger).post(
        "/v1/chat/completions", json=BODY
    )

    assert [(row.status, row.partial) for row in ledger.rows] == [(502, True)]


def test_clean_stream_row_is_not_partial() -> None:
    ledger = InMemoryLedger()

    _client(FakeBackend(streams=[[TextDelta(text="hi"), STOP]]), ledger).post(
        "/v1/chat/completions", json=BODY
    )

    assert [(row.status, row.partial) for row in ledger.rows] == [(200, False)]


# --- time to first token ---


def test_time_to_first_token_is_recorded_for_a_stream() -> None:
    ledger = InMemoryLedger()

    _client(FakeBackend(streams=[[TextDelta(text="hi"), STOP]]), ledger).post(
        "/v1/chat/completions", json=BODY
    )

    row = ledger.rows[0]
    assert row.time_to_first_token_ms is not None
    assert 0 <= row.time_to_first_token_ms <= row.total_latency_ms


def test_failure_before_the_first_chunk_has_no_first_token_time() -> None:
    ledger = InMemoryLedger()

    # One failure per attempt, so the retries run out and the last one is the answer.
    _client(FakeBackend(streams=[[ErrorEvent(message="broke at once")]] * 3), ledger).post(
        "/v1/chat/completions", json=BODY
    )

    assert [row.time_to_first_token_ms for row in ledger.rows] == [None]


# --- ledger failure during a stream ---


def test_ledger_write_failure_does_not_cut_the_stream_short(
    caplog: pytest.LogCaptureFixture,
) -> None:
    backend = FakeBackend(streams=[[TextDelta(text="hi"), STOP]])

    with caplog.at_level(logging.ERROR):
        response = _client(backend, _BrokenLedger()).post("/v1/chat/completions", json=BODY)

    assert response.status_code == 200
    assert response.text.endswith("data: [DONE]\n\n")
    assert "ledger" in caplog.text.lower()
