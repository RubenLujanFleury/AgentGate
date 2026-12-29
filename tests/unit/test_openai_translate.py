"""Specs for the OpenAI wire schemas and their translation to and from core/.

Unsupported fields must be rejected and named, never dropped.
"""

import pytest
from pydantic import ValidationError

from agentgate.api.openai.schemas import ChatRequest
from agentgate.api.openai.translate import to_core_request, to_wire_response
from agentgate.core.errors import RequestRejected
from agentgate.core.types import (
    Message,
    Response,
    TextPart,
    ToolCallPart,
    ToolResultPart,
    Usage,
)


def _request(**overrides: object) -> ChatRequest:
    body: dict[str, object] = {
        "model": "claude-haiku",
        "messages": [{"role": "user", "content": "hi"}],
    }
    body.update(overrides)
    return ChatRequest.model_validate(body)


def test_assistant_tool_call_with_null_content_is_accepted() -> None:
    request = _request(
        messages=[
            {"role": "user", "content": "weather?"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "get_weather", "arguments": '{"city": "Ottawa"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "18C"},
        ]
    )

    core = to_core_request(request)

    assert core.messages[1].parts == [
        ToolCallPart(id="call_1", name="get_weather", arguments={"city": "Ottawa"})
    ]
    assert core.messages[2].parts == [ToolResultPart(tool_call_id="call_1", content="18C")]


def test_string_and_text_part_content_both_map_to_text_parts() -> None:
    as_string = to_core_request(_request())
    as_parts = to_core_request(
        _request(messages=[{"role": "user", "content": [{"type": "text", "text": "hi"}]}])
    )

    assert as_string.messages[0].parts == [TextPart(text="hi")]
    assert as_parts.messages[0].parts == [TextPart(text="hi")]


def test_tool_message_without_tool_call_id_is_rejected() -> None:
    request = _request(messages=[{"role": "tool", "content": "18C"}])

    with pytest.raises(RequestRejected) as excinfo:
        to_core_request(request)

    assert excinfo.value.field == "tool_call_id"


def test_max_completion_tokens_maps_to_max_tokens() -> None:
    core = to_core_request(_request(max_completion_tokens=256))

    assert core.max_tokens == 256


def test_max_tokens_and_max_completion_tokens_together_are_rejected() -> None:
    with pytest.raises(RequestRejected) as excinfo:
        to_core_request(_request(max_tokens=10, max_completion_tokens=20))

    assert excinfo.value.field == "max_completion_tokens"


def test_stop_string_becomes_a_list() -> None:
    core = to_core_request(_request(stop="END"))

    assert core.stop == ["END"]


def test_tools_map_to_core_tool_definitions() -> None:
    core = to_core_request(
        _request(
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "get_weather",
                        "description": "Weather for a city",
                        "parameters": {
                            "type": "object",
                            "properties": {"city": {"type": "string"}},
                        },
                    },
                }
            ],
            tool_choice="auto",
        )
    )

    assert len(core.tools) == 1
    assert core.tools[0].name == "get_weather"
    assert core.tools[0].description == "Weather for a city"
    assert core.tools[0].parameters["properties"] == {"city": {"type": "string"}}


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("tool_choice", "required"),
        ("stream_options", {"include_usage": True}),  # only valid with stream: true
    ],
)
def test_unsupported_fields_are_rejected_by_name(field: str, value: object) -> None:
    with pytest.raises(RequestRejected) as excinfo:
        to_core_request(_request(**{field: value}))

    assert excinfo.value.field == field


def test_unknown_field_fails_validation_and_names_it() -> None:
    with pytest.raises(ValidationError) as excinfo:
        _request(top_p=0.9)

    assert any("top_p" in err["loc"] for err in excinfo.value.errors())


def test_unknown_content_part_type_fails_validation() -> None:
    with pytest.raises(ValidationError):
        _request(messages=[{"role": "user", "content": [{"type": "image_url", "url": "x"}]}])


def test_tool_call_arguments_that_are_not_json_are_rejected() -> None:
    request = _request(
        messages=[
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "get_weather", "arguments": "{not json"},
                    }
                ],
            }
        ]
    )

    with pytest.raises(RequestRejected) as excinfo:
        to_core_request(request)

    assert excinfo.value.field == "tool_calls"


def test_tool_only_reply_has_null_content_and_json_arguments() -> None:
    reply = Response(
        id="msg_1",
        model="claude-haiku",
        created=1,
        message=Message(
            role="assistant",
            parts=[ToolCallPart(id="call_1", name="get_weather", arguments={"city": "Ottawa"})],
        ),
        finish_reason="tool_calls",
        usage=Usage(prompt_tokens=5, completion_tokens=3),
    )

    wire = to_wire_response(reply)

    message = wire.choices[0].message
    assert message.content is None
    assert message.tool_calls is not None
    assert message.tool_calls[0].function.arguments == '{"city": "Ottawa"}'
    assert wire.choices[0].finish_reason == "tool_calls"
    assert wire.usage.total_tokens == 8


def test_content_filter_finish_reason_reaches_the_wire_response() -> None:
    reply = Response(
        id="msg_1",
        model="claude-haiku",
        created=1,
        message=Message(role="assistant", parts=[TextPart(text="")]),
        finish_reason="content_filter",
        usage=Usage(prompt_tokens=5, completion_tokens=0),
    )

    assert to_wire_response(reply).choices[0].finish_reason == "content_filter"


def test_cut_off_tool_call_without_arguments_has_empty_string_arguments() -> None:
    reply = Response(
        id="msg_1",
        model="claude-haiku",
        created=1,
        message=Message(
            role="assistant",
            parts=[ToolCallPart(id="call_1", name="get_time", arguments=None)],
        ),
        finish_reason="length",
        usage=Usage(prompt_tokens=5, completion_tokens=3),
    )

    wire = to_wire_response(reply)

    assert wire.choices[0].message.tool_calls is not None
    assert wire.choices[0].message.tool_calls[0].function.arguments == ""
    assert wire.choices[0].finish_reason == "length"
