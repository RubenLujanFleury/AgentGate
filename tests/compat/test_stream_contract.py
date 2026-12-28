"""Contract suite: the same stream cases run against all three backends. No network calls.

Each case has one expected event sequence. The fake replays it. The Anthropic adapter reads a
recorded stream from tests/fixtures. The openai_compat adapter reads chunks through a mocked
transport. Usage events are not compared: Anthropic reports token counts before the text and
again at the end (ADR 0006), an OpenAI-format upstream reports them only at the end, and each
adapter's unit tests check the counts.
"""

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from agentgate.backends.anthropic import AnthropicBackend
from agentgate.backends.base import Backend
from agentgate.backends.fake import FakeBackend
from agentgate.backends.openai_compat import OpenAICompatBackend
from agentgate.core.stream import (
    ErrorEvent,
    FinishEvent,
    StreamEvent,
    TextDelta,
    ToolCallArgumentsDelta,
    ToolCallStart,
    UsageEvent,
)
from agentgate.core.types import Message, Request, TextPart

FIXTURES = Path(__file__).parent.parent / "fixtures"
API_KEY = "sk-test-secret-key"
BASE_URL = "http://localhost:11434/v1"
DONE = b"data: [DONE]\n\n"
REQUEST = Request(model="m", messages=[Message(role="user", parts=[TextPart(text="hi")])])

TEXT = "text"
TOOL = "tool_call"
FAILURE = "mid_stream_failure"
# The message end_with_terminal adds when a source ends without a finish (core/stream.py).
STREAM_ENDED_EARLY = "Upstream stream ended before it finished"

# The events every backend must produce. An error's text is blanked by _shape, because each
# provider words its own failure.
EXPECTED: dict[str, list[StreamEvent]] = {
    TEXT: [
        TextDelta(text="One, two"),
        TextDelta(text=", three."),
        FinishEvent(finish_reason="stop"),
    ],
    TOOL: [
        TextDelta(text="Okay"),
        TextDelta(text=","),
        TextDelta(text=" let"),
        TextDelta(text="'s"),
        TextDelta(text=" check"),
        ToolCallStart(index=0, id="toolu_01T1x1fJ34qAmk2tNTrN7Up6", name="get_weather"),
        ToolCallArgumentsDelta(index=0, arguments='{"location":'),
        ToolCallArgumentsDelta(index=0, arguments=' "San'),
        ToolCallArgumentsDelta(index=0, arguments=" Francisc"),
        ToolCallArgumentsDelta(index=0, arguments="o,"),
        ToolCallArgumentsDelta(index=0, arguments=' CA"}'),
        FinishEvent(finish_reason="tool_calls"),
    ],
    FAILURE: [TextDelta(text="One, two"), ErrorEvent(message="")],
}

# The recorded Anthropic stream for each case.
RECORDED = {
    TEXT: "anthropic_stream_text.sse",
    TOOL: "anthropic_stream_tool_use.sse",
    FAILURE: "anthropic_stream_error.sse",
}

# Anthropic event types the adapter knows. The adapter skips any other type without a word,
# so a fixture from a newer API is caught here, not by the adapter.
ANTHROPIC_EVENTS = {
    "message_start",
    "content_block_start",
    "content_block_delta",
    "content_block_stop",
    "message_delta",
    "message_stop",
    "ping",
    "error",
}
# The nested types the adapter reads: the delta types in _translate_delta and the content block
# types in _translate and _from_messages_reply.
ANTHROPIC_DELTA_TYPES = {"text_delta", "input_json_delta"}
ANTHROPIC_BLOCK_TYPES = {"text", "tool_use"}

TOOL_ARGUMENT_PIECES = ['{"location":', ' "San', " Francisc", "o,", ' CA"}']


def _sse(*chunks: object) -> bytes:
    return "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks).encode()


def _chunk(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
    return {
        "id": "chatcmpl-1",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        "usage": None,
    }


# The OpenAI-format chunks for each case, sent through the mocked transport.
OPENAI_CHUNKS: dict[str, bytes] = {
    TEXT: _sse(
        _chunk({"role": "assistant", "content": ""}),
        _chunk({"content": "One, two"}),
        _chunk({"content": ", three."}),
        _chunk({}, finish="stop"),
    )
    + DONE,
    TOOL: _sse(
        _chunk({"role": "assistant", "content": ""}),
        *[_chunk({"content": text}) for text in ["Okay", ",", " let", "'s", " check"]],
        _chunk(
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "toolu_01T1x1fJ34qAmk2tNTrN7Up6",
                        "type": "function",
                        "function": {"name": "get_weather", "arguments": ""},
                    }
                ]
            }
        ),
        *[
            _chunk({"tool_calls": [{"index": 0, "function": {"arguments": piece}}]})
            for piece in TOOL_ARGUMENT_PIECES
        ],
        _chunk({}, finish="tool_calls"),
    )
    + DONE,
    FAILURE: _sse(
        _chunk({"role": "assistant", "content": ""}),
        _chunk({"content": "One, two"}),
        {
            "id": "chatcmpl-1",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "error"}],
            "error": {"message": "Provider disconnected", "code": 502},
        },
    ),
}


def _shape(events: list[StreamEvent]) -> list[StreamEvent]:
    return [
        ErrorEvent(message="") if isinstance(event, ErrorEvent) else event
        for event in events
        if not isinstance(event, UsageEvent)
    ]


def _collect(backend: Backend) -> list[StreamEvent]:
    async def run() -> list[StreamEvent]:
        return [event async for event in backend.stream(REQUEST)]

    return asyncio.run(run())


def _mocked(body: bytes) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _fake(scenario: str) -> Backend:
    return FakeBackend(streams=[EXPECTED[scenario]])


def _anthropic(scenario: str) -> Backend:
    body = (FIXTURES / RECORDED[scenario]).read_bytes()
    return AnthropicBackend(api_key=API_KEY, client=_mocked(body))


def _openai_compat(scenario: str) -> Backend:
    return OpenAICompatBackend(base_url=BASE_URL, client=_mocked(OPENAI_CHUNKS[scenario]))


BACKENDS: list[Callable[[str], Backend]] = [_fake, _anthropic, _openai_compat]
BACKEND_IDS = ["fake", "anthropic", "openai_compat"]


@pytest.mark.parametrize("backend", BACKENDS, ids=BACKEND_IDS)
@pytest.mark.parametrize("scenario", [TEXT, TOOL, FAILURE])
def test_backend_gives_the_contract_events(
    backend: Callable[[str], Backend], scenario: str
) -> None:
    events = _collect(backend(scenario))

    # A failure must come from the adapter's own error handling, not end_with_terminal's fallback.
    assert ErrorEvent(message=STREAM_ENDED_EARLY) not in events
    assert _shape(events) == EXPECTED[scenario]


def _unknown_anthropic_events(body: bytes) -> set[str]:
    # The adapter dispatches on the "type" inside each data payload, not on the event: line.
    unknown: set[str] = set()
    for line in body.splitlines():
        if not line.startswith(b"data:"):
            continue
        event = json.loads(line.removeprefix(b"data:"))
        if event["type"] not in ANTHROPIC_EVENTS:
            unknown.add(event["type"])
        if event["type"] == "content_block_delta":
            unknown |= {event["delta"]["type"]} - ANTHROPIC_DELTA_TYPES
        if event["type"] == "content_block_start":
            unknown |= {event["content_block"]["type"]} - ANTHROPIC_BLOCK_TYPES
    return unknown


@pytest.mark.parametrize("scenario", [TEXT, TOOL, FAILURE])
def test_recorded_anthropic_fixture_has_only_known_event_types(scenario: str) -> None:
    body = (FIXTURES / RECORDED[scenario]).read_bytes()

    assert _unknown_anthropic_events(body) == set()


def test_fixture_with_an_unknown_event_type_is_flagged() -> None:
    body = b'event: message_stop\ndata: {"type": "message_stop_v2"}\n\n'

    assert _unknown_anthropic_events(body) == {"message_stop_v2"}


def test_fixture_with_an_unknown_nested_type_is_flagged() -> None:
    body = (
        b'event: content_block_start\ndata: {"type": "content_block_start", "index": 0, '
        b'"content_block": {"type": "new_block"}}\n\n'
        b'event: content_block_delta\ndata: {"type": "content_block_delta", "index": 0, '
        b'"delta": {"type": "new_delta", "text": "x"}}\n\n'
    )

    assert _unknown_anthropic_events(body) == {"new_block", "new_delta"}
