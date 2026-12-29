"""Live check against a local Ollama server. Skipped unless LIVE_OLLAMA=1.

Makes small requests to the model, so it never runs by default. To run it on purpose:
    LIVE_OLLAMA=1 uv run pytest tests/live -s
OLLAMA_BASE_URL is the OpenAI-compatible base URL (default http://127.0.0.1:11434/v1).
The model is llama3.2:1b, which must be pulled into that server first.
"""

import asyncio
import json
import os

import pytest

from agentgate.backends.openai_compat import OpenAICompatBackend
from agentgate.core.stream import (
    FinishEvent,
    StreamEvent,
    ToolCallArgumentsDelta,
    ToolCallStart,
)
from agentgate.core.types import Message, Request, TextPart, ToolCallPart, ToolDefinition

pytestmark = pytest.mark.skipif(
    os.environ.get("LIVE_OLLAMA") != "1",
    reason="live test: set LIVE_OLLAMA=1 to run",
)

MODEL = "llama3.2:1b"
PROMPT = "Call the tool now. Write no other text."


def _stream_one_call(tool: ToolDefinition) -> list[StreamEvent]:
    backend = OpenAICompatBackend(
        base_url=os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    )
    request = Request(
        model=MODEL,
        max_tokens=200,
        tools=[tool],
        messages=[Message(role="user", parts=[TextPart(text=PROMPT)])],
    )

    async def collect() -> list[StreamEvent]:
        return [event async for event in backend.stream(request)]

    return asyncio.run(collect())


def _streamed_arguments(events: list[StreamEvent], name: str) -> str:
    """The concatenated arguments of the call to `name`. Fails if the model did not make it."""
    starts = [event for event in events if isinstance(event, ToolCallStart)]
    indexes = [start.index for start in starts if start.name == name]
    assert indexes, f"the model did not call {name}"
    arguments = "".join(
        event.arguments
        for event in events
        if isinstance(event, ToolCallArgumentsDelta) and event.index == indexes[0]
    )
    assert any(isinstance(event, FinishEvent) for event in events), "the stream did not finish"
    return arguments


def test_ollama_no_argument_tool_streams_empty_object() -> None:
    tool = ToolDefinition(
        name="get_time",
        description="Get the current time. Takes no arguments.",
        parameters={"type": "object", "properties": {}},
    )

    arguments = _streamed_arguments(_stream_one_call(tool), "get_time")

    assert json.loads(arguments) == {}
    assert arguments == "{}"


def test_ollama_tool_without_parameters_streams_empty_object() -> None:
    # No parameters at all: the client sent only a name and a description.
    tool = ToolDefinition(name="list_timezones", description="List timezones. Takes no arguments.")

    arguments = _streamed_arguments(_stream_one_call(tool), "list_timezones")

    assert json.loads(arguments) == {}
    assert arguments == "{}"


def test_ollama_complete_never_returns_an_empty_object_for_a_cut_off_call() -> None:
    # Cut the reply short with a small budget. If a tool call starts, a call cut by length
    # must not come back as {}. The 1B model often writes a cut call as text, which skips the check.
    backend = OpenAICompatBackend(
        base_url=os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    )
    tool = ToolDefinition(
        name="write_note",
        description="Save a note. The text argument holds the whole note.",
        parameters={
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    )
    request = Request(
        model=MODEL,
        max_tokens=8,
        tools=[tool],
        messages=[
            Message(role="user", parts=[TextPart(text="Write a 300-word note about the sea.")])
        ],
    )

    response = asyncio.run(backend.complete(request))

    calls = [part for part in response.message.parts if isinstance(part, ToolCallPart)]
    if not calls:
        pytest.skip("the model wrote the call as text, so no structured call was cut off")
    assert response.finish_reason == "length"
    assert calls[0].arguments != {}, "a call cut by length must not come back as {}"
