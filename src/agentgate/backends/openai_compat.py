"""OpenAI-compatible chat adapter. One adapter covers OpenAI, OpenRouter, and Ollama.

Each provider differs only in base URL and key. Ollama needs no key.
"""

import json
import time
from collections.abc import AsyncGenerator
from typing import Literal

import httpx

from agentgate.core.errors import BackendError
from agentgate.core.stream import StreamEvent
from agentgate.core.types import (
    Message,
    Part,
    Request,
    Response,
    TextPart,
    ToolCallPart,
    ToolResultPart,
    Usage,
)

_FINISH_REASONS: dict[str, Literal["stop", "length", "tool_calls"]] = {
    "stop": "stop",
    "length": "length",
    "tool_calls": "tool_calls",
}


class OpenAICompatBackend:
    """Calls any endpoint that speaks POST {base_url}/chat/completions."""

    name = "openai_compat"

    def __init__(
        self,
        base_url: str,
        api_key: str | None = None,
        client: httpx.AsyncClient | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        # base_url includes the version path, e.g. https://api.openai.com/v1 or
        # http://localhost:11434/v1 for Ollama.
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._client = client or httpx.AsyncClient()
        self._timeout_seconds = timeout_seconds

    async def complete(self, request: Request) -> Response:
        """Send one non-streaming request. Raises BackendError on any upstream failure."""
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}
        try:
            response = await self._client.post(
                f"{self._base_url}/chat/completions",
                json=_to_payload(request),
                headers=headers,
                timeout=self._timeout_seconds,
            )
        except httpx.TransportError:
            raise BackendError("Upstream request failed or timed out") from None

        if not 200 <= response.status_code < 300:
            raise BackendError(
                "Upstream returned an error status", status_code=response.status_code
            )
        try:
            reply = response.json()
        except ValueError:
            raise BackendError("Upstream reply was not JSON") from None
        return _from_reply(reply, request.model)

    def stream(self, request: Request) -> AsyncGenerator[StreamEvent, None]:
        """Not built yet. Present so this adapter still satisfies the Backend protocol."""
        raise BackendError("Streaming is not supported by this backend yet")


def _to_payload(request: Request) -> dict[str, object]:
    payload: dict[str, object] = {
        "model": request.model,
        "messages": [_to_wire_message(m) for m in request.messages],
    }
    if request.max_tokens is not None:
        payload["max_tokens"] = request.max_tokens
    if request.temperature is not None:
        payload["temperature"] = request.temperature
    if request.stop:
        payload["stop"] = request.stop
    if request.tools:
        payload["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                },
            }
            for tool in request.tools
        ]
    return payload


def _to_wire_message(message: Message) -> dict[str, object]:
    results = [p for p in message.parts if isinstance(p, ToolResultPart)]
    if results:
        return {
            "role": "tool",
            "tool_call_id": results[0].tool_call_id,
            "content": results[0].content,
        }

    text = "".join(p.text for p in message.parts if isinstance(p, TextPart))
    calls: list[dict[str, object]] = [
        {
            "id": p.id,
            "type": "function",
            "function": {"name": p.name, "arguments": json.dumps(p.arguments)},
        }
        for p in message.parts
        if isinstance(p, ToolCallPart)
    ]
    # OpenAI sends content: null when the message is only tool calls.
    content = text if text or not calls else None
    wire: dict[str, object] = {"role": message.role, "content": content}
    if calls:
        wire["tool_calls"] = calls
    return wire


def _from_reply(reply: object, model: str) -> Response:
    """Map a chat completion reply to a core Response. Raises BackendError on bad shape."""
    if not isinstance(reply, dict):
        raise BackendError("Upstream reply was not an object")
    choices, usage = reply.get("choices"), reply.get("usage")
    if not isinstance(choices, list) or not choices or not isinstance(usage, dict):
        raise BackendError("Upstream reply was missing expected fields")
    choice = choices[0]
    message = choice.get("message") if isinstance(choice, dict) else None
    if not isinstance(message, dict):
        raise BackendError("Upstream reply had no message")

    prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
    if (
        not (isinstance(prompt, int) and isinstance(completion, int))
        or prompt < 0
        or completion < 0
    ):
        raise BackendError("Upstream reply had invalid usage")

    content = message.get("content") or ""
    if not isinstance(content, str):
        raise BackendError("Upstream reply had non-text content")
    parts: list[Part] = [TextPart(text=content)]
    for call in message.get("tool_calls") or []:
        parts.append(_from_tool_call(call))

    finish = choice.get("finish_reason")
    reply_id = reply.get("id")
    return Response(
        id=reply_id if isinstance(reply_id, str) else "",
        model=model,
        created=int(time.time()),
        message=Message(role="assistant", parts=parts),
        finish_reason=_FINISH_REASONS.get(finish) if isinstance(finish, str) else None,
        usage=Usage(prompt_tokens=prompt, completion_tokens=completion),
    )


def _from_tool_call(call: object) -> ToolCallPart:
    if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
        raise BackendError("Upstream tool call was malformed")
    function = call["function"]
    try:
        arguments = json.loads(function.get("arguments") or "{}")
    except (TypeError, ValueError):
        raise BackendError("Upstream tool call was malformed") from None
    call_id, name = call.get("id"), function.get("name")
    if not (isinstance(call_id, str) and isinstance(name, str) and isinstance(arguments, dict)):
        raise BackendError("Upstream tool call was malformed")
    return ToolCallPart(id=call_id, name=name, arguments=arguments)
