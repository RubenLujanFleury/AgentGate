"""Conversation fingerprints: the canonical message form and its HMAC-SHA256 (ADR 0012).

Pure functions. The input is OpenAI wire-shaped message dicts (`model_dump` of the wire
schemas). Only the digest is ever stored, never the messages.
"""

import hashlib
import hmac
import json
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any


def canonical_messages(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [_canonical_message(message) for message in messages]


def fingerprint(key: bytes, messages: Sequence[Mapping[str, Any]]) -> str:
    payload = json.dumps(
        canonical_messages(messages),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    # NFC over the whole payload, so composed and decomposed text hash the same.
    normalized = unicodedata.normalize("NFC", payload).encode("utf-8")
    return hmac.new(key, normalized, hashlib.sha256).hexdigest()


def _canonical_message(message: Mapping[str, Any]) -> dict[str, Any]:
    canonical: dict[str, Any] = {
        "role": message["role"],
        "content": _content_text(message.get("content")),
    }
    tool_calls = message.get("tool_calls")
    if tool_calls:
        canonical["tool_calls"] = [_canonical_call(call) for call in tool_calls]
    if message.get("tool_call_id"):
        canonical["tool_call_id"] = message["tool_call_id"]
    if message.get("name"):
        canonical["name"] = message["name"]
    return canonical


def _content_text(content: str | list[Mapping[str, Any]] | None) -> str:
    # The wire schema accepts only text parts, so other part types never get here.
    # ponytail: add a rule for other part types when the schema accepts them (this changes IDs).
    if content is None:
        return ""
    if isinstance(content, str):
        text = content
    else:
        text = "".join(part["text"] for part in content)
    return unicodedata.normalize("NFC", text).strip()


def _canonical_call(call: Mapping[str, Any]) -> dict[str, Any]:
    function = call["function"]
    return {
        "id": call["id"],
        "name": function["name"],
        "arguments": _arguments(function.get("arguments") or ""),
    }


def _arguments(raw: str) -> str:
    try:
        return json.dumps(
            json.loads(raw), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
    except ValueError:
        return raw
