"""Live check against the real Anthropic API. Skipped unless LIVE_ANTHROPIC=1.

Makes one small paid request, so it never runs by default. To run it on purpose:
    LIVE_ANTHROPIC=1 uv run pytest tests/live -s
ANTHROPIC_API_KEY must be set in the environment (load .env first).
"""

import asyncio
import os

import pytest

from agentgate.backends.anthropic import AnthropicBackend
from agentgate.core.types import Message, Request, TextPart, ToolCallPart, ToolDefinition

pytestmark = pytest.mark.skipif(
    os.environ.get("LIVE_ANTHROPIC") != "1",
    reason="live test: set LIVE_ANTHROPIC=1 to run",
)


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
