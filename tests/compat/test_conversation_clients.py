"""Compatibility: conversation identity across the OpenAI SDK and LangChain clients (issue #57).

The real clients send each turn's history back as they serialize it. Every request of one
conversation must get the same conversation.id, read from its request span. The backend is the
scripted fake; spans go to an in-memory exporter. No network calls.
Run: uv run pytest tests/compat/test_conversation_clients.py -q
"""

from typing import Any

import openai
from fastapi.testclient import TestClient
from langchain.agents import create_agent
from langchain_core.messages import HumanMessage
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import SecretStr

from agentgate.api.app import create_app
from agentgate.backends.fake import FakeBackend
from agentgate.config import Settings
from agentgate.core.types import Message, Response, TextPart, ToolCallPart, Usage
from agentgate.observability.otel import OtelRecorder

MODEL = "claude-haiku-5-5"
GATEWAY_KEY = "gw-test-key"
SETTINGS = Settings(
    commit_hash="abc1234",
    database_url="postgresql://unused",
    anthropic_api_key="k",
    gateway_api_key=GATEWAY_KEY,
    trace_hash_key="test-trace-hash-key-not-real",
)
USAGE = Usage(prompt_tokens=10, completion_tokens=5)


def _tool_reply() -> Response:
    return Response(
        id="msg_1",
        model=MODEL,
        created=0,
        message=Message(
            role="assistant",
            parts=[ToolCallPart(id="call_1", name="get_weather", arguments={"city": "Ottawa"})],
        ),
        finish_reason="tool_calls",
        usage=USAGE,
    )


def _text_reply(text: str) -> Response:
    return Response(
        id="msg_2",
        model=MODEL,
        created=0,
        message=Message(role="assistant", parts=[TextPart(text=text)]),
        finish_reason="stop",
        usage=USAGE,
    )


def _app(backend: FakeBackend, exporter: InMemorySpanExporter) -> TestClient:
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    app = create_app(
        SETTINGS,
        backend,
        served_models=(MODEL,),
        recorder=OtelRecorder(tracer_provider=provider),
    )
    return TestClient(app)


def _conversation_ids(exporter: InMemorySpanExporter) -> list[str]:
    requests = [span for span in exporter.get_finished_spans() if span.name == "request"]
    ids = []
    for span in requests:
        assert span.attributes is not None
        ids.append(str(span.attributes["conversation.id"]))
    return ids


def test_openai_sdk_turns_share_one_conversation_id() -> None:
    exporter = InMemorySpanExporter()
    sdk = openai.OpenAI(
        base_url="http://testserver/v1",
        api_key=GATEWAY_KEY,
        http_client=_app(FakeBackend(script=[_tool_reply(), _text_reply("18C")]), exporter),
        max_retries=0,
    )
    messages: list[Any] = [{"role": "user", "content": "Weather in Ottawa?"}]

    first = sdk.chat.completions.create(model=MODEL, messages=messages)
    # The SDK's own message object, serialized as a client would before sending it back.
    messages.append(first.choices[0].message.model_dump(exclude_none=True))
    messages.append({"role": "tool", "tool_call_id": "call_1", "content": "18C"})
    second = sdk.chat.completions.create(model=MODEL, messages=messages)

    assert second.choices[0].message.content == "18C"
    ids = _conversation_ids(exporter)
    assert len(ids) == 2
    assert ids[0] == ids[1]


@tool
def get_weather(city: str) -> str:
    """Get the current weather for a city."""
    return "18C"


def test_langchain_agent_requests_share_one_conversation_id() -> None:
    exporter = InMemorySpanExporter()
    backend = FakeBackend(script=[_tool_reply(), _text_reply("It is 18C in Ottawa.")])
    model = ChatOpenAI(
        model=MODEL,
        base_url="http://testserver/v1",
        api_key=SecretStr(GATEWAY_KEY),
        http_client=_app(backend, exporter),
        max_retries=0,
    )
    agent = create_agent(model, [get_weather])

    agent.invoke({"messages": [HumanMessage(content="Weather in Ottawa?")]})

    # Two model calls in one agent run: the tool call, then the answer. Both are one conversation.
    ids = _conversation_ids(exporter)
    assert len(ids) == 2
    assert ids[0] == ids[1]
