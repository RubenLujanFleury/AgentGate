"""Specs for the core types. Parts are a discriminated union on `type`."""

import pytest
from pydantic import TypeAdapter, ValidationError

from agentgate.core.stream import StreamEvent
from agentgate.core.types import Message, Request, TextPart, ToolCallPart, ToolResultPart


def test_tool_call_message_round_trips_through_dict() -> None:
    message = Message(
        role="assistant",
        parts=[
            TextPart(text="Checking."),
            ToolCallPart(id="call_1", name="get_weather", arguments={"city": "Ottawa"}),
        ],
    )

    restored = Message.model_validate(message.model_dump())

    assert restored == message
    assert isinstance(restored.parts[1], ToolCallPart)


def test_tool_result_part_is_selected_by_type() -> None:
    message = Message.model_validate(
        {
            "role": "tool",
            "parts": [{"type": "tool_result", "tool_call_id": "call_1", "content": "18C"}],
        }
    )

    assert message.parts == [ToolResultPart(tool_call_id="call_1", content="18C")]


def test_unknown_part_type_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Message.model_validate({"role": "user", "parts": [{"type": "image", "url": "x"}]})


def test_request_needs_at_least_one_message() -> None:
    with pytest.raises(ValidationError):
        Request(model="claude", messages=[])


@pytest.mark.parametrize(
    "event",
    [
        {"type": "text_delta"},
        {"type": "tool_call_start", "index": 0, "id": "call_1"},
        {"type": "tool_call_start", "id": "call_1", "name": "get_weather"},
        {"type": "tool_call_arguments_delta", "arguments": "{}"},
        {"type": "usage"},
        {"type": "finish"},
        {"type": "error"},
        {"text": "no type"},
    ],
)
def test_event_with_a_missing_required_field_is_rejected(event: dict[str, object]) -> None:
    adapter: TypeAdapter[StreamEvent] = TypeAdapter(StreamEvent)

    with pytest.raises(ValidationError):
        adapter.validate_python(event)
