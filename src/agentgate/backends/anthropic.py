"""Anthropic Messages API adapter."""

import logging
import time
from typing import Literal

import httpx

from agentgate.core.errors import BackendError
from agentgate.core.types import (
    Message,
    Part,
    Request,
    Response,
    TextPart,
    ToolCallPart,
    ToolDefinition,
    ToolResultPart,
    Usage,
)

logger = logging.getLogger("agentgate.backends.anthropic")

# If calls start failing after this bump, fall back to "2023-06-01" and check the migration notes.
_API_VERSION = "2026-10-21"
_FINISH_REASONS: dict[str, Literal["stop", "length", "tool_calls"]] = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
}


class AnthropicBackend:
    """Calls the Anthropic Messages API and returns a core Response."""

    name = "anthropic"

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.anthropic.com",
        client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 30.0,
        default_max_tokens: int = 1024,
    ) -> None:
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._client = client or httpx.AsyncClient()
        self._timeout_seconds = timeout_seconds
        self._default_max_tokens = default_max_tokens

    async def complete(self, request: Request) -> Response:
        """Send one non-streaming request. Raises BackendError on any upstream failure."""
        payload = _to_messages_payload(request, self._default_max_tokens)
        headers = {"x-api-key": self._api_key, "anthropic-version": _API_VERSION}
        try:
            response = await self._client.post(
                f"{self._base_url}/v1/messages",
                json=payload,
                headers=headers,
                timeout=self._timeout_seconds,
            )
        except httpx.TransportError:
            raise BackendError("Upstream request failed or timed out") from None

        if not 200 <= response.status_code < 300:
            _log_upstream_error(response)
            raise BackendError(
                "Upstream returned an error status", status_code=response.status_code
            )

        try:
            reply = response.json()
        except ValueError:
            raise BackendError("Upstream reply was not JSON") from None
        if not isinstance(reply, dict):
            raise BackendError("Upstream reply was not an object")
        return _from_messages_reply(reply, request.model)


def _log_upstream_error(response: httpx.Response) -> None:
    """Log Anthropic's error type and message for operators. Never logs the request or the key."""
    try:
        error = response.json()["error"]
        detail = f"{error['type']}: {error['message']}"
    except (ValueError, KeyError, TypeError):
        detail = "no parsable error body"
    logger.warning("upstream status=%s %s", response.status_code, detail[:300])


def _to_messages_payload(request: Request, default_max_tokens: int) -> dict[str, object]:
    """Build the Messages API JSON body. System text goes in `system`; tool parts become blocks."""
    system: list[str] = []
    messages: list[dict[str, object]] = []
    for message in request.messages:
        if message.role == "system":
            system.append(_text_of(message))
        else:
            # Anthropic has no "tool" role: tool results travel as user content blocks.
            role = "user" if message.role == "tool" else message.role
            messages.append({"role": role, "content": _content_of(message)})

    payload: dict[str, object] = {
        "model": request.model,
        "max_tokens": request.max_tokens if request.max_tokens is not None else default_max_tokens,
        "messages": messages,
    }
    if system:
        payload["system"] = "\n\n".join(system)
    if request.tools:
        payload["tools"] = [_to_anthropic_tool(tool) for tool in request.tools]
    if request.temperature is not None:
        payload["temperature"] = request.temperature
    if request.stop:
        payload["stop_sequences"] = request.stop
    return payload


def _text_of(message: Message) -> str:
    return "".join(part.text for part in message.parts if isinstance(part, TextPart))


def _content_of(message: Message) -> str | list[dict[str, object]]:
    """Plain text stays a string. Anything with tool parts becomes a list of content blocks."""
    if all(isinstance(part, TextPart) for part in message.parts):
        return _text_of(message)
    blocks: list[dict[str, object]] = []
    for part in message.parts:
        if isinstance(part, TextPart):
            blocks.append({"type": "text", "text": part.text})
        elif isinstance(part, ToolCallPart):
            blocks.append(
                {"type": "tool_use", "id": part.id, "name": part.name, "input": part.arguments}
            )
        elif isinstance(part, ToolResultPart):
            blocks.append(
                {"type": "tool_result", "tool_use_id": part.tool_call_id, "content": part.content}
            )
    return blocks


def _to_anthropic_tool(tool: ToolDefinition) -> dict[str, object]:
    return {
        "name": tool.name,
        "description": tool.description,
        "input_schema": tool.parameters or {"type": "object", "properties": {}},
    }


def _from_messages_reply(reply: dict[str, object], model: str) -> Response:
    """Map a Messages API reply to a core Response. Raises BackendError on bad shape."""
    content = reply.get("content")
    usage = reply.get("usage")
    reply_id = reply.get("id")
    if (
        not isinstance(content, list)
        or not isinstance(usage, dict)
        or not isinstance(reply_id, str)
    ):
        raise BackendError("Upstream reply was missing expected fields")

    prompt = usage.get("input_tokens")
    completion = usage.get("output_tokens")
    if (
        not isinstance(prompt, int)
        or not isinstance(completion, int)
        or prompt < 0
        or completion < 0
    ):
        raise BackendError("Upstream reply had invalid usage")

    text = "".join(
        block["text"]
        for block in content
        if isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
    )
    parts: list[Part] = [TextPart(text=text)]
    for block in content:
        if isinstance(block, dict) and block.get("type") == "tool_use":
            tool_id, name, arguments = block.get("id"), block.get("name"), block.get("input")
            if not (
                isinstance(tool_id, str) and isinstance(name, str) and isinstance(arguments, dict)
            ):
                raise BackendError("Upstream tool call was malformed")
            parts.append(ToolCallPart(id=tool_id, name=name, arguments=arguments))

    stop = reply.get("stop_reason")
    finish_reason = _FINISH_REASONS.get(stop) if isinstance(stop, str) else None

    return Response(
        id=reply_id,
        model=model,
        created=int(time.time()),
        message=Message(role="assistant", parts=parts),
        finish_reason=finish_reason,
        usage=Usage(prompt_tokens=prompt, completion_tokens=completion),
    )
