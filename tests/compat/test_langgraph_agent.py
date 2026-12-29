"""Compatibility: a LangChain create_agent ReAct agent finishes a task through the gateway.

The agent's model is langchain-openai's ChatOpenAI, pointed at the gateway in process, so every
model call crosses the OpenAI edge (ADR 0003). The backend is the scripted fake, which replays
the tool calls and answers. No network calls.
"""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import BaseTool, tool
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from agentgate.api.app import create_app
from agentgate.backends.fake import FakeBackend
from agentgate.config import Settings
from agentgate.core.errors import BackendError
from agentgate.core.types import (
    Message,
    Request,
    Response,
    TextPart,
    ToolCallPart,
    ToolResultPart,
    Usage,
)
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


class _RecordingBackend(FakeBackend):
    """The scripted fake, plus a record of each request the gateway hands to the backend."""

    def __init__(self, script: list[Response | BackendError]) -> None:
        super().__init__(script)
        self.requests: list[Request] = []

    async def complete(self, request: Request) -> Response:
        self.requests.append(request)
        return await super().complete(request)


def _agent(
    script: list[Response | BackendError], weather: BaseTool
) -> tuple[Any, _RecordingBackend]:
    backend = _RecordingBackend(script)
    app = create_app(SETTINGS, backend, served_models=(MODEL,), ledger=InMemoryLedger())
    model = ChatOpenAI(
        model=MODEL,
        base_url="http://testserver/v1",
        api_key=SecretStr(GATEWAY_KEY),
        http_client=TestClient(app),
        max_retries=0,
    )
    return create_agent(model, [weather]), backend


def test_agent_finishes_the_task_with_the_scripted_tool_call() -> None:
    agent, backend = _agent(
        [_tool_call("get_weather", "call_1"), _text("It is 18C in Ottawa.")], get_weather
    )

    result = agent.invoke(QUESTION)

    assert backend.script == []
    # The model's tool call reaches the agent with the right name and arguments.
    calls = [c for m in result["messages"] if isinstance(m, AIMessage) for c in m.tool_calls]
    assert [(c["name"], c["args"], c["id"]) for c in calls] == [
        ("get_weather", {"city": "Ottawa"}, "call_1")
    ]
    tool_results = [m for m in result["messages"] if isinstance(m, ToolMessage)]
    assert [m.content for m in tool_results] == ["18C"]
    # The second request carries the tool call and its result back to the model, via the gateway.
    assert len(backend.requests) == 2
    sent = [part for m in backend.requests[1].messages for part in m.parts]
    assert [p for p in sent if isinstance(p, ToolCallPart)] == [
        ToolCallPart(id="call_1", name="get_weather", arguments={"city": "Ottawa"})
    ]
    assert [p for p in sent if isinstance(p, ToolResultPart)] == [
        ToolResultPart(tool_call_id="call_1", content="18C")
    ]
    # The final answer is the scripted text, which quotes the tool's output.
    assert result["messages"][-1].content == "It is 18C in Ottawa."


def test_agent_stops_after_a_tool_error_instead_of_looping() -> None:
    # The agent re-raises a tool's exception rather than returning it to the model.
    agent, backend = _agent(
        [_tool_call("flaky_weather", "call_1"), _text("never requested")], flaky_weather
    )

    with pytest.raises(RuntimeError, match="weather service is down"):
        agent.invoke(QUESTION)

    # The model was asked once. The reply scripted after the error was never requested.
    assert len(backend.script) == 1
