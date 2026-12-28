"""Compatibility: a LangGraph prebuilt ReAct agent finishes a task through the gateway.

The agent's model is langchain-openai's ChatOpenAI, pointed at the gateway in process, so every
model call crosses the OpenAI edge (ADR 0003). The backend is the scripted fake, which replays
the tool calls and answers. No network calls.
"""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage, ToolMessage
from langchain_core.tools import BaseTool, tool
from langchain_openai import ChatOpenAI
from langgraph.prebuilt import create_react_agent
from pydantic import SecretStr

from agentgate.api.app import create_app
from agentgate.backends.fake import FakeBackend
from agentgate.config import Settings
from agentgate.core.types import Message, Response, TextPart, ToolCallPart, Usage
from agentgate.storage.ledger import InMemoryLedger

MODEL = "claude-haiku-5-5"
GATEWAY_KEY = "gw-test-key"
SETTINGS = Settings(
    commit_hash="abc1234",
    database_url="postgresql://unused",
    anthropic_api_key="k",
    gateway_api_key=GATEWAY_KEY,
)
USAGE = Usage(prompt_tokens=10, completion_tokens=5)
QUESTION = {"messages": [HumanMessage(content="Weather in Ottawa?")]}


@tool
def get_weather(city: str) -> str:
    """Get the current weather for a city."""
    return "18C"


@tool
def flaky_weather(city: str) -> str:
    """Get the current weather for a city."""
    raise RuntimeError("weather service is down")


def _tool_call(name: str, call_id: str) -> Response:
    return Response(
        id=f"msg_{call_id}",
        model=MODEL,
        created=0,
        message=Message(
            role="assistant",
            parts=[ToolCallPart(id=call_id, name=name, arguments={"city": "Ottawa"})],
        ),
        finish_reason="tool_calls",
        usage=USAGE,
    )


def _text(text: str) -> Response:
    return Response(
        id="msg_text",
        model=MODEL,
        created=0,
        message=Message(role="assistant", parts=[TextPart(text=text)]),
        finish_reason="stop",
        usage=USAGE,
    )


def _agent(script: list[Response], weather: BaseTool) -> tuple[Any, FakeBackend]:
    backend = FakeBackend(script)
    app = create_app(SETTINGS, backend, served_models=(MODEL,), ledger=InMemoryLedger())
    model = ChatOpenAI(
        model=MODEL,
        base_url="http://testserver/v1",
        api_key=SecretStr(GATEWAY_KEY),
        http_client=TestClient(app),
        max_retries=0,
    )
    return create_react_agent(model, [weather]), backend


def test_agent_finishes_the_task_with_the_scripted_tool_call() -> None:
    agent, backend = _agent(
        [_tool_call("get_weather", "call_1"), _text("It is 18C in Ottawa.")], get_weather
    )

    result = agent.invoke(QUESTION)

    assert backend.script == []
    tool_results = [m for m in result["messages"] if isinstance(m, ToolMessage)]
    assert [m.content for m in tool_results] == ["18C"]
    assert result["messages"][-1].content == "It is 18C in Ottawa."


def test_agent_stops_after_a_tool_error_instead_of_looping() -> None:
    # The prebuilt agent re-raises a tool's exception rather than returning it to the model.
    agent, backend = _agent(
        [_tool_call("flaky_weather", "call_1"), _text("never requested")], flaky_weather
    )

    with pytest.raises(RuntimeError, match="weather service is down"):
        agent.invoke(QUESTION)

    # The model was asked once. The reply scripted after the error was never requested.
    assert len(backend.script) == 1
