"""Live check against the real Anthropic API. Skipped unless LIVE_ANTHROPIC=1.

Makes one small paid request, so it never runs by default. To run it on purpose:
    LIVE_ANTHROPIC=1 uv run pytest tests/live -s
ANTHROPIC_API_KEY must be set in the environment (load .env first).
"""

import asyncio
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
    assert "ottawa" in str(calls[0].arguments.get("city", "")).lower()


def test_no_argument_tool_call_cut_off_by_max_tokens_streams_empty_object() -> None:
    # A small max_tokens cuts the reply inside the tool call, before any input streams.
    request = Request(
        model="claude-haiku-5-5",
        max_tokens=12,
        tools=[NO_ARGUMENT_TOOL],
        messages=[
            Message(role="system", parts=[TextPart(text=NO_TEXT_INSTRUCTION)]),
            _user("Call the get_time tool now."),
        ],
    )

    name, arguments, finish = _no_argument_call(_stream(request))

    assert name == "get_time"
    assert arguments == "{}"
    if finish.finish_reason == "length":
        print("\nPATH: max_tokens (the tool call was cut off, finish length)")
    else:
        # The model finished the call within one token, so the max_tokens path did not run.
        print(f"\nPATH: tool_use (finished before the cut, finish {finish.finish_reason})")
        assert finish.finish_reason == "tool_calls"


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
