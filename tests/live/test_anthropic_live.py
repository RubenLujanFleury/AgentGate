"""Live check against the real Anthropic API. Skipped unless LIVE_ANTHROPIC=1.

Makes one small paid request, so it never runs by default. To run it on purpose:
    LIVE_ANTHROPIC=1 uv run pytest tests/live -s
ANTHROPIC_API_KEY must be set in the environment (load .env first).
"""

import asyncio
import json
import os

import pytest

from agentgate.backends.anthropic import AnthropicBackend
from agentgate.core.stream import (
    FinishEvent,
    StreamEvent,
    ToolCallArgumentsDelta,
    ToolCallStart,
)
from agentgate.core.types import Message, Request, TextPart, ToolCallPart, ToolDefinition

pytestmark = pytest.mark.skipif(
    os.environ.get("LIVE_ANTHROPIC") != "1",
    reason="live test: set LIVE_ANTHROPIC=1 to run",
)

NO_ARGUMENT_TOOL = ToolDefinition(
    name="get_time",
    description="Get the current time. Takes no arguments.",
    parameters={"type": "object", "properties": {}},
)
WRITE_NOTE_TOOL = ToolDefinition(
    name="write_note",
    description="Save a note. The text argument holds the whole note.",
    parameters={
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
    },
)
NO_TEXT_INSTRUCTION = "Answer only by calling the tool. Write no text before or after the call."


def _user(text: str) -> Message:
    return Message(role="user", parts=[TextPart(text=text)])


def _stream(request: Request) -> list[StreamEvent]:
    backend = AnthropicBackend(api_key=os.environ["ANTHROPIC_API_KEY"])

    async def collect() -> list[StreamEvent]:
        return [event async for event in backend.stream(request)]

    return asyncio.run(collect())


def _no_argument_call(events: list[StreamEvent]) -> tuple[str, str, FinishEvent]:
    """The first tool call's name, its streamed arguments, and the one finish event."""
    starts = [event for event in events if isinstance(event, ToolCallStart)]
    assert starts, f"the model did not start the tool call: {events}"
    index = starts[0].index
    arguments = "".join(
        event.arguments
        for event in events
        if isinstance(event, ToolCallArgumentsDelta) and event.index == index
    )
    finishes = [event for event in events if isinstance(event, FinishEvent)]
    assert len(finishes) == 1, "the stream did not finish with one finish event"
    return starts[0].name, arguments, finishes[0]


def test_real_model_calls_a_tool() -> None:
    backend = AnthropicBackend(api_key=os.environ["ANTHROPIC_API_KEY"])
    request = Request(
        model="claude-haiku-5-5",
        max_tokens=200,
        tools=[
            ToolDefinition(
                name="get_weather",
                description="Get the current weather for a city",
                parameters={
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                    "required": ["city"],
                },
            )
        ],
        messages=[
            Message(
                role="user",
                parts=[TextPart(text="What is the weather in Ottawa? Use the tool.")],
            )
        ],
    )

    response = asyncio.run(backend.complete(request))

    calls = [part for part in response.message.parts if isinstance(part, ToolCallPart)]
    assert response.finish_reason == "tool_calls"
    assert calls, "the model did not call the tool"
    assert calls[0].name == "get_weather"
    assert "ottawa" in str((calls[0].arguments or {}).get("city", "")).lower()


def test_tool_call_cut_off_by_max_tokens_streams_no_empty_object() -> None:
    # The model is asked for a ~500-word note (well over 200 tokens). The 200-token budget cuts
    # the reply inside the "text" argument, after the call starts, with room for a short preamble.
    request = Request(
        model="claude-haiku-5-5",
        max_tokens=200,
        tools=[WRITE_NOTE_TOOL],
        messages=[
            Message(role="system", parts=[TextPart(text=NO_TEXT_INSTRUCTION)]),
            _user("Call the write_note tool with a note of about 500 words about the ocean."),
        ],
    )

    events = _stream(request)
    name, arguments, finish = _no_argument_call(events)

    assert name == "write_note"
    assert finish.finish_reason == "length", (
        "the model finished the tool call before the max_tokens cut, so the partial path did not "
        f"run (finish {finish.finish_reason}). Events: {events}"
    )
    # The cut can land before any argument text streams. Either way the call must not look complete.
    assert arguments != "{}", f"a call cut off by length must not stream {{}}. Events: {events}"
    try:
        json.loads(arguments)
    except ValueError:
        pass
    else:
        raise AssertionError(f"the gateway completed the cut-off arguments: {arguments!r}")
    print(f"\nPARTIAL ARGUMENTS ({len(arguments)} chars): {arguments!r}")


def test_no_argument_tool_call_that_finishes_streams_empty_object() -> None:
    request = Request(
        model="claude-haiku-5-5",
        max_tokens=200,
        tools=[NO_ARGUMENT_TOOL],
        messages=[
            Message(role="system", parts=[TextPart(text=NO_TEXT_INSTRUCTION)]),
            _user("Call the get_time tool now."),
        ],
    )

    name, arguments, finish = _no_argument_call(_stream(request))

    assert name == "get_time"
    assert arguments == "{}"
    assert finish.finish_reason == "tool_calls"


def test_complete_cut_off_tool_call_has_no_arguments() -> None:
    # The same cut as the streaming test above, through complete(). The call started, but no
    # argument text arrived, so its arguments are None, not {}.
    backend = AnthropicBackend(api_key=os.environ["ANTHROPIC_API_KEY"])
    request = Request(
        model="claude-haiku-5-5",
        max_tokens=200,
        tools=[WRITE_NOTE_TOOL],
        messages=[
            Message(role="system", parts=[TextPart(text=NO_TEXT_INSTRUCTION)]),
            _user("Call the write_note tool with a note of about 500 words about the ocean."),
        ],
    )

    response = asyncio.run(backend.complete(request))

    calls = [part for part in response.message.parts if isinstance(part, ToolCallPart)]
    assert response.finish_reason == "length"
    assert calls, "the cut came before the call started"
    assert calls[0].arguments is None, f"a cut-off call must not carry {calls[0].arguments!r}"
