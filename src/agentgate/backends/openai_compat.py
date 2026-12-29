"""OpenAI-compatible chat adapter. One adapter covers OpenAI, OpenRouter, and Ollama.

Each provider differs only in base URL and key. Ollama needs no key.
"""

import json
import time
from collections.abc import AsyncGenerator
from typing import Any

import httpx

from agentgate.backends.sse import sse_data
from agentgate.core.errors import BackendError, BackendTimeout, retry_after_seconds
from agentgate.core.stream import (
    ErrorEvent,
    FinishEvent,
    StreamEvent,
    TextDelta,
    ToolCallArgumentsDelta,
    ToolCallStart,
    UsageEvent,
    end_with_terminal,
)
from agentgate.core.types import (
    FinishReason,
    Message,
    Part,
    Request,
    Response,
    TextPart,
    ToolCallPart,
    ToolResultPart,
    Usage,
)

_FINISH_REASONS: dict[str, FinishReason] = {
    "stop": "stop",
    "length": "length",
    "tool_calls": "tool_calls",
    "content_filter": "content_filter",
    # Unmapped on purpose: function_call is the deprecated form of tool_calls, and its streamed
    # deltas are not read, so there is no call to finish.
}


class OpenAICompatBackend:
    """Calls any endpoint that speaks POST {base_url}/chat/completions."""

    name = "openai_compat"
    supports_tools = True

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
        try:
            response = await self._client.post(
                f"{self._base_url}/chat/completions",
                json=_to_payload(request),
                headers=self._headers(),
                timeout=self._timeout_seconds,
            )
        except httpx.TimeoutException:
            raise BackendTimeout("Upstream request timed out") from None
        except httpx.TransportError:
            raise BackendError("Upstream request failed") from None
        except httpx.DecodingError:
            # Reading the body failed, so the reply is malformed, not a failed request.
            raise BackendError("Upstream reply was not JSON") from None

        if not 200 <= response.status_code < 300:
            raise BackendError(
                "Upstream returned an error status",
                status_code=response.status_code,
                retry_after=retry_after_seconds(response.headers.get("retry-after")),
            )
        try:
            reply = response.json()
        except ValueError:
            raise BackendError("Upstream reply was not JSON") from None
        try:
            return _from_reply(reply, request.model)
        except BackendError as exc:
            # The upstream billed this reply even though it cannot be used.
            exc.usage = _reported_usage(reply)
            raise

    def stream(self, request: Request) -> AsyncGenerator[StreamEvent, None]:
        """Send one streaming request. The call starts when the first event is awaited.

        Raises BackendError if upstream can't be reached or refuses the request.
        A failure after that is an ErrorEvent.
        """
        return end_with_terminal(self._stream_events(request))

    async def _stream_events(self, request: Request) -> AsyncGenerator[StreamEvent, None]:
        # Usage is only sent when asked for. OpenAI puts it in a last chunk after the finish.
        payload = _to_payload(request) | {"stream": True, "stream_options": {"include_usage": True}}
        translator = _ChunkTranslator()
        opened = False
        try:
            async with self._client.stream(
                "POST",
                f"{self._base_url}/chat/completions",
                json=payload,
                headers=self._headers(),
                timeout=self._timeout_seconds,
            ) as response:
                if not 200 <= response.status_code < 300:
                    raise BackendError(
                        "Upstream returned an error status",
                        status_code=response.status_code,
                        retry_after=retry_after_seconds(response.headers.get("retry-after")),
                    )
                opened = True
                async for data in sse_data(response.aiter_bytes()):
                    if data.strip() == b"[DONE]":
                        return
                    for event in translator.feed(data):
                        yield event
        except httpx.TimeoutException:
            if not opened:
                raise BackendTimeout("Upstream request timed out") from None
            yield ErrorEvent(message="Upstream timed out mid-stream", timeout=True)
        except httpx.RequestError:
            if not opened:
                raise BackendError("Upstream request failed") from None
            yield ErrorEvent(message="Upstream connection failed mid-stream")

    def _headers(self) -> dict[str, str]:
        # Ollama needs no key, so an empty one sends no header.
        return {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}


class _ChunkTranslator:
    """Turns one stream's chat.completion.chunk events into core events.

    Tool-call indexes are the upstream's own, which already start at 0.
    """

    def __init__(self) -> None:
        self._started: set[int] = set()
        self._with_arguments: set[int] = set()

    def feed(self, data: bytes) -> list[StreamEvent]:
        try:
            chunk = json.loads(data)
            # OpenRouter sends "error" with finish_reason "error" when its provider fails mid-reply.
            if chunk.get("error") is not None or any(
                choice.get("finish_reason") == "error" for choice in chunk.get("choices") or []
            ):
                return [ErrorEvent(message="Upstream reported an error mid-reply")]
            events: list[StreamEvent] = []
            if chunk.get("usage") is not None:
                usage = chunk["usage"]
                events.append(
                    UsageEvent(
                        usage=Usage(
                            prompt_tokens=usage["prompt_tokens"],
                            completion_tokens=usage["completion_tokens"],
                        )
                    )
                )
            for choice in chunk.get("choices") or []:
                events += self._translate_choice(choice)
            return events
        except (AttributeError, KeyError, TypeError, ValueError):
            return [ErrorEvent(message="Upstream sent a malformed stream event")]

    def _translate_choice(self, choice: dict[str, Any]) -> list[StreamEvent]:
        delta = choice["delta"]
        events: list[StreamEvent] = []
        if delta.get("content"):
            events.append(TextDelta(text=delta["content"]))
        for call in delta.get("tool_calls") or []:
            index = call["index"]
            function = call.get("function") or {}
            if index not in self._started:
                self._started.add(index)
                events.append(ToolCallStart(index=index, id=call["id"], name=function["name"]))
            if function.get("arguments"):
                self._with_arguments.add(index)
                events.append(ToolCallArgumentsDelta(index=index, arguments=function["arguments"]))
        if choice.get("finish_reason") is not None:
            reason = _FINISH_REASONS.get(choice["finish_reason"])
            if reason == "tool_calls":
                # A tool that takes no input streams no JSON at all. A call cut by length gets none.
                events += [
                    ToolCallArgumentsDelta(index=index, arguments="{}")
                    for index in sorted(self._started - self._with_arguments)
                ]
            events.append(FinishEvent(finish_reason=reason))
        return events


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
            "function": {
                "name": p.name,
                "arguments": json.dumps(p.arguments or {}),
            },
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


def _reported_usage(reply: object) -> Usage | None:
    """The usage a reply reports, when both counts are whole and not negative. Else None."""
    usage = reply.get("usage") if isinstance(reply, dict) else None
    if not isinstance(usage, dict):
        return None
    prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
    if not (isinstance(prompt, int) and isinstance(completion, int)):
        return None
    if prompt < 0 or completion < 0:
        return None
    return Usage(prompt_tokens=prompt, completion_tokens=completion)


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
    finish = choice.get("finish_reason")
    finish_reason = _FINISH_REASONS.get(finish) if isinstance(finish, str) else None
    parts: list[Part] = [TextPart(text=content)]
    for call in message.get("tool_calls") or []:
        parts.append(_from_tool_call(call, finished=finish_reason == "tool_calls"))

    reply_id = reply.get("id")
    return Response(
        id=reply_id if isinstance(reply_id, str) else "",
        model=model,
        created=int(time.time()),
        message=Message(role="assistant", parts=parts),
        finish_reason=finish_reason,
        usage=Usage(prompt_tokens=prompt, completion_tokens=completion),
    )


def _from_tool_call(call: object, finished: bool) -> ToolCallPart:
    """Map one tool call. With no argument text, it is {} only if the reply finished normally."""
    if not isinstance(call, dict) or not isinstance(call.get("function"), dict):
        raise BackendError("Upstream tool call was malformed")
    function = call["function"]
    raw = function.get("arguments")
    try:
        arguments = json.loads(raw) if raw else ({} if finished else None)
    except (TypeError, ValueError):
        raise BackendError("Upstream tool call was malformed") from None
    call_id, name = call.get("id"), function.get("name")
    if not (
        isinstance(call_id, str)
        and isinstance(name, str)
        and (isinstance(arguments, dict) or (arguments is None and not raw))
    ):
        raise BackendError("Upstream tool call was malformed")
    return ToolCallPart(id=call_id, name=name, arguments=arguments)
