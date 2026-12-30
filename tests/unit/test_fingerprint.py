"""Specs for the canonical form and HMAC fingerprint (ADR 0012).

Run: uv run pytest tests/unit/test_fingerprint.py -q
"""

import pytest

from agentgate.session.fingerprint import canonical_messages, fingerprint

KEY = b"test-hash-key-not-real"
USER = {"role": "user", "content": "Plan a trip"}


def test_plain_string_and_list_of_text_parts_have_the_same_fingerprint() -> None:
    parts = {
        "role": "user",
        "content": [{"type": "text", "text": "Plan "}, {"type": "text", "text": "a trip"}],
    }

    assert fingerprint(KEY, [parts]) == fingerprint(KEY, [USER])


def test_tool_call_arguments_are_reserialized_with_sorted_keys_and_no_spaces() -> None:
    spaced = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "c1",
                "type": "function",
                "function": {"name": "f", "arguments": '{ "b" : 2, "a": 1 }'},
            }
        ],
    }
    compact = {
        "role": "assistant",
        "tool_calls": [{"id": "c1", "function": {"name": "f", "arguments": '{"a":1,"b":2}'}}],
    }

    assert canonical_messages([spaced]) == canonical_messages([compact])
    assert canonical_messages([spaced])[0]["tool_calls"][0]["arguments"] == '{"a":1,"b":2}'


def test_arguments_that_do_not_parse_are_kept_as_sent() -> None:
    message = {
        "role": "assistant",
        "tool_calls": [{"id": "c1", "function": {"name": "f", "arguments": "{not json"}}],
    }

    assert canonical_messages([message])[0]["tool_calls"][0]["arguments"] == "{not json"


def test_content_is_trimmed_and_nfc_normalized() -> None:
    decomposed = {"role": "user", "content": "  cafe\u0301 \n"}
    composed = {"role": "user", "content": "café"}

    assert canonical_messages([decomposed]) == canonical_messages([composed])
    assert canonical_messages([composed])[0]["content"] == "café"


def test_null_content_is_the_same_as_empty_content() -> None:
    assert canonical_messages([{"role": "assistant", "content": None}]) == canonical_messages(
        [{"role": "assistant", "content": ""}]
    )


def test_empty_name_is_omitted_and_a_present_name_counts() -> None:
    bare = canonical_messages([{"role": "user", "content": "x", "name": ""}])[0]
    named = canonical_messages([{"role": "user", "content": "x", "name": "alice"}])[0]

    assert "name" not in bare
    assert named["name"] == "alice"
    assert fingerprint(KEY, [named]) != fingerprint(KEY, [bare])


def test_tool_message_keeps_its_tool_call_id() -> None:
    other = {"role": "tool", "tool_call_id": "c2", "content": "18C"}
    same = {"role": "tool", "tool_call_id": "c1", "content": "18C"}

    assert fingerprint(KEY, [other]) != fingerprint(KEY, [same])


def test_fingerprint_is_stable_and_is_a_hex_sha256_digest() -> None:
    first = fingerprint(KEY, [USER])

    assert first == fingerprint(KEY, [USER])
    assert len(first) == 64
    int(first, 16)  # raises if not hex


def test_different_key_gives_a_different_fingerprint() -> None:
    assert fingerprint(KEY, [USER]) != fingerprint(b"another-test-key", [USER])


@pytest.mark.parametrize(
    "other",
    [
        {"role": "user", "content": "Plan a trip!"},
        {"role": "assistant", "content": "Plan a trip"},
    ],
)
def test_a_change_in_meaning_changes_the_fingerprint(other: dict[str, str]) -> None:
    assert fingerprint(KEY, [USER]) != fingerprint(KEY, [other])
