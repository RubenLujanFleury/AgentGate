"""Specs for conversation identity through the gateway (issue #57, ADR 0012).

Each request's `conversation.id` is read from its request span. Spans go to an in-memory
exporter. The backend is FakeBackend, so no network is used.
Run: uv run pytest tests/unit/test_conversation_identity.py -q
"""

import logging
from typing import Any

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from agentgate.api.app import create_app
from agentgate.backends.fake import FakeBackend
from agentgate.config import Settings
from agentgate.core.stream import (
    FinishEvent,
    StreamEvent,
    TextDelta,
    ToolCallArgumentsDelta,
    ToolCallStart,
    UsageEvent,
)
from agentgate.core.types import Message, Response, TextPart, ToolCallPart, Usage
from agentgate.observability.otel import OtelRecorder
from agentgate.session.conversations import ConversationStore, MemoryConversationStore

MODEL = "claude-haiku-5-5"
GATEWAY_KEY = "gw-test-key"
AUTH = {"Authorization": f"Bearer {GATEWAY_KEY}"}
TRACE_KEY = "test-trace-hash-key-not-real"
SETTINGS = Settings(
    commit_hash="abc1234",
    database_url="postgresql://unused",
    anthropic_api_key="k",
    gateway_api_key=GATEWAY_KEY,
    trace_hash_key=TRACE_KEY,
)
USAGE = Usage(prompt_tokens=3, completion_tokens=2)


def _reply(*parts: TextPart | ToolCallPart, finish: str) -> Response:
    return Response(
        id="msg_1",
        model=MODEL,
        created=0,
        message=Message(role="assistant", parts=list(parts)),
        finish_reason=finish,  # type: ignore[arg-type]
        usage=USAGE,
    )


TEXT_REPLY = _reply(TextPart(text="hello"), finish="stop")
TOOL_REPLY = _reply(
    ToolCallPart(id="call_1", name="get_weather", arguments={"city": "Paris", "unit": "c"}),
    finish="tool_calls",
)
TEXT_STREAM: list[StreamEvent] = [
    TextDelta(text="hel"),
    TextDelta(text="lo"),
    UsageEvent(usage=USAGE),
    FinishEvent(finish_reason="stop"),
]
# The arguments arrive in two fragments, as a streaming provider sends them.
TOOL_STREAM: list[StreamEvent] = [
    ToolCallStart(index=0, id="call_1", name="get_weather"),
    ToolCallArgumentsDelta(index=0, arguments='{"city": '),
    ToolCallArgumentsDelta(index=0, arguments='"Paris", "unit": "c"}'),
    UsageEvent(usage=USAGE),
    FinishEvent(finish_reason="tool_calls"),
]

USER1: dict[str, Any] = {"role": "user", "content": "Plan a trip to Paris"}
USER2: dict[str, Any] = {"role": "user", "content": "And Rome?"}
USER3: dict[str, Any] = {"role": "user", "content": "Pick a hotel"}
ASSISTANT_TEXT: dict[str, Any] = {"role": "assistant", "content": "hello"}
TOOL_RESULT: dict[str, Any] = {"role": "tool", "tool_call_id": "call_1", "content": "18C"}

# Ways a client can echo the tool-call reply back. All must match the stored reply.
ECHOES_OF_TOOL_REPLY = [
    {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "get_weather", "arguments": '{"city": "Paris", "unit": "c"}'},
            }
        ],
    },
    {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "get_weather", "arguments": '{"unit":"c","city":"Paris"}'},
            }
        ],
    },
    {
        "role": "assistant",
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "arguments": '{ "unit" : "c",\n "city": "Paris" }',
                },
            }
        ],
    },
]


@pytest.fixture
def exporter() -> InMemorySpanExporter:
    return InMemorySpanExporter()


def _client(
    backend: FakeBackend,
    exporter: InMemorySpanExporter,
    store: ConversationStore | None = None,
) -> TestClient:
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    app = create_app(
        SETTINGS,
        backend,
        served_models=(MODEL,),
        recorder=OtelRecorder(tracer_provider=provider),
        conversations=store,
    )
    return TestClient(app, headers=AUTH)


def _send(
    client: TestClient, exporter: InMemorySpanExporter, messages: list[Any], *, stream: bool = False
) -> str:
    """Send one request and return the conversation.id on its request span."""
    body: dict[str, Any] = {"model": MODEL, "messages": messages}
    if stream:
        body["stream"] = True
    before = len(exporter.get_finished_spans())
    response = client.post("/v1/chat/completions", json=body)
    assert response.status_code == 200, response.text
    new_spans = exporter.get_finished_spans()[before:]
    requests = [span for span in new_spans if span.name == "request"]
    assert len(requests) == 1 and requests[0].attributes is not None
    return str(requests[0].attributes["conversation.id"])


def test_every_request_gets_a_conversation_id(exporter: InMemorySpanExporter) -> None:
    client = _client(FakeBackend(script=[TEXT_REPLY]), exporter)

    assert _send(client, exporter, [USER1]) != ""


def test_a_follow_up_turn_continues_the_conversation(exporter: InMemorySpanExporter) -> None:
    client = _client(FakeBackend(script=[TEXT_REPLY, TEXT_REPLY, TEXT_REPLY]), exporter)

    first = _send(client, exporter, [USER1])
    second = _send(client, exporter, [USER1, ASSISTANT_TEXT, USER2])
    third = _send(
        client,
        exporter,
        [USER1, ASSISTANT_TEXT, USER2, {"role": "assistant", "content": "hello"}, USER3],
    )

    assert second == first
    assert third == first


@pytest.mark.parametrize("echo", ECHOES_OF_TOOL_REPLY)
def test_re_serialized_tool_call_history_keeps_the_conversation(
    echo: dict[str, Any], exporter: InMemorySpanExporter
) -> None:
    client = _client(FakeBackend(script=[TOOL_REPLY, TEXT_REPLY]), exporter)

    first = _send(client, exporter, [USER1])
    second = _send(client, exporter, [USER1, echo, TOOL_RESULT])

    assert second == first


def test_user_content_as_text_parts_matches_the_plain_string(
    exporter: InMemorySpanExporter,
) -> None:
    parts_user = {"role": "user", "content": [{"type": "text", "text": "Plan a trip to Paris"}]}
    client = _client(FakeBackend(script=[TEXT_REPLY, TEXT_REPLY]), exporter)

    first = _send(client, exporter, [parts_user])
    second = _send(client, exporter, [USER1, ASSISTANT_TEXT, USER2])

    assert second == first


def test_trailing_whitespace_in_the_echoed_reply_is_ignored(exporter: InMemorySpanExporter) -> None:
    client = _client(FakeBackend(script=[TEXT_REPLY, TEXT_REPLY]), exporter)

    first = _send(client, exporter, [USER1])
    echoed = {"role": "assistant", "content": "hello \n"}
    second = _send(client, exporter, [USER1, echoed, USER2])

    assert second == first


def test_streamed_turns_continue_the_conversation(exporter: InMemorySpanExporter) -> None:
    client = _client(FakeBackend(streams=[TEXT_STREAM, TEXT_STREAM]), exporter)

    first = _send(client, exporter, [USER1], stream=True)
    second = _send(client, exporter, [USER1, ASSISTANT_TEXT, USER2], stream=True)

    assert second == first


def test_streamed_tool_call_arguments_are_joined_before_fingerprinting(
    exporter: InMemorySpanExporter,
) -> None:
    client = _client(FakeBackend(streams=[TOOL_STREAM, TEXT_STREAM]), exporter)

    first = _send(client, exporter, [USER1], stream=True)
    second = _send(client, exporter, [USER1, ECHOES_OF_TOOL_REPLY[0], TOOL_RESULT], stream=True)

    assert second == first


def test_two_conversations_with_different_first_messages_get_different_ids(
    exporter: InMemorySpanExporter,
) -> None:
    client = _client(FakeBackend(script=[TEXT_REPLY, TEXT_REPLY, TEXT_REPLY]), exporter)

    first = _send(client, exporter, [USER1])
    other = _send(client, exporter, [USER2])
    first_again = _send(client, exporter, [USER1, ASSISTANT_TEXT, USER2])

    assert other != first
    assert first_again == first


def test_request_without_an_assistant_message_always_starts_a_new_conversation(
    exporter: InMemorySpanExporter,
) -> None:
    client = _client(FakeBackend(script=[TEXT_REPLY, TEXT_REPLY]), exporter)

    first = _send(client, exporter, [USER1])
    # Same text as the first conversation's first message, and no assistant message.
    fresh = _send(client, exporter, [USER1])

    assert fresh != first


def test_parallel_requests_with_the_same_history_split_into_two_conversations(
    exporter: InMemorySpanExporter,
) -> None:
    client = _client(FakeBackend(script=[TEXT_REPLY, TEXT_REPLY, TEXT_REPLY]), exporter)
    history = [USER1, ASSISTANT_TEXT, USER2]

    first = _send(client, exporter, [USER1])
    winner = _send(client, exporter, history)
    loser = _send(client, exporter, history)

    assert winner == first
    assert loser != first


def test_two_runs_with_the_same_history_keep_separate_conversation_ids(
    exporter: InMemorySpanExporter,
) -> None:
    client = _client(FakeBackend(script=[TEXT_REPLY] * 5), exporter)
    history = [USER1, ASSISTANT_TEXT, USER2]

    run_a = _send(client, exporter, [USER1])
    run_b = _send(client, exporter, [USER1])
    next_1 = _send(client, exporter, history)
    next_2 = _send(client, exporter, history)
    spare = _send(client, exporter, history)

    # Identical histories cannot be told apart, so which run gets which ID is arbitrary. What
    # must hold: each run has its own ID, each entry is claimed once, and no third claim gets one.
    assert run_a != run_b
    assert {next_1, next_2} == {run_a, run_b}
    assert spare not in {run_a, run_b}


def test_a_named_assistant_reply_keeps_its_name_for_the_next_turn(
    exporter: InMemorySpanExporter,
) -> None:
    named = {"role": "assistant", "name": "planner", "content": "earlier"}
    client = _client(FakeBackend(script=[TEXT_REPLY, TEXT_REPLY]), exporter)

    first = _send(client, exporter, [USER1, named, USER2])
    # The client echoes the reply with the same name it sent on the earlier assistant message.
    echoed = {"role": "assistant", "name": "planner", "content": "hello"}
    second = _send(client, exporter, [USER1, named, USER2, echoed, USER3])

    assert second == first


def test_a_store_outage_still_answers_with_a_new_conversation_id(
    exporter: InMemorySpanExporter,
) -> None:
    class BrokenStore:
        async def remember(self, fingerprint: str, conversation_id: str) -> None:
            raise RuntimeError("store is down")

        async def claim(self, fingerprint: str) -> str | None:
            raise RuntimeError("store is down")

    client = _client(FakeBackend(script=[TEXT_REPLY, TEXT_REPLY]), exporter, BrokenStore())

    first = _send(client, exporter, [USER1])
    second = _send(client, exporter, [USER1, ASSISTANT_TEXT, USER2])

    assert first and second and first != second


def test_a_client_retry_of_the_same_request_starts_a_new_conversation(
    exporter: InMemorySpanExporter,
) -> None:
    client = _client(FakeBackend(script=[TEXT_REPLY, TEXT_REPLY, TEXT_REPLY]), exporter)
    history = [USER1, ASSISTANT_TEXT, USER2]

    _send(client, exporter, [USER1])
    original = _send(client, exporter, history)
    retried = _send(client, exporter, history)

    assert retried != original


def test_message_text_is_not_in_any_span_log_line_or_stored_key(
    exporter: InMemorySpanExporter, caplog: pytest.LogCaptureFixture
) -> None:
    marker = "zz-private-marker-41"
    store = MemoryConversationStore(ttl=3600)
    client = _client(FakeBackend(script=[TEXT_REPLY, TEXT_REPLY]), exporter, store)
    caplog.set_level(logging.DEBUG)

    _send(client, exporter, [{"role": "user", "content": marker}])
    _send(client, exporter, [{"role": "user", "content": marker}, ASSISTANT_TEXT, USER2])

    spans = [span for span in exporter.get_finished_spans()]
    for span in spans:
        assert marker not in str(dict(span.attributes or {}))
    assert marker not in caplog.text
    assert marker not in repr(vars(store))
    assert TRACE_KEY not in caplog.text
