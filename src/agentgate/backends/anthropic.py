"""Anthropic Messages API adapter."""

import json
import logging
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
    ToolDefinition,
    ToolResultPart,
    Usage,
)

logger = logging.getLogger("agentgate.backends.anthropic")

# If calls start failing after this bump, fall back to "2023-06-01" and check the migration notes.
_API_VERSION = "2026-10-21"
_NO_DETAIL = "no parsable error body"
_FINISH_REASONS: dict[str, FinishReason] = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "model_context_window_exceeded": "length",
    "server_timeout": "length",
    "tool_use": "tool_calls",
    "refusal": "content_filter",
    # Unmapped on purpose, so the finish has no reason: pause_turn (the client resends to
    # continue) and schema_enforcement_failed (the reply is discarded). Neither is a stop.
}


class AnthropicBackend:
    """Calls the Anthropic Messages API and returns a core Response."""

    name = "anthropic"
    supports_tools = True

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
        try:
            response = await self._client.post(
                f"{self._base_url}/v1/messages",
                json=payload,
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
            _log_upstream_error(response)
            raise BackendError(
                "Upstream returned an error status",
                status_code=response.status_code,
                retry_after=retry_after_seconds(response.headers.get("retry-after")),
            )

        try:
            reply = response.json()
        except ValueError:
            raise BackendError("Upstream reply was not JSON") from None
        if not isinstance(reply, dict):
            raise BackendError("Upstream reply was not an object")
        try:
            return _from_messages_reply(reply, request.model)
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
        payload = _to_messages_payload(request, self._default_max_tokens) | {"stream": True}
        translator = _StreamTranslator()
        opened = False
        try:
            async with self._client.stream(
                "POST",
                f"{self._base_url}/v1/messages",
                json=payload,
                headers=self._headers(),
                timeout=self._timeout_seconds,
            ) as response:
                if not 200 <= response.status_code < 300:
                    await response.aread()
                    _log_upstream_error(response)
                    raise BackendError(
                        "Upstream returned an error status",
                        status_code=response.status_code,
                        retry_after=retry_after_seconds(response.headers.get("retry-after")),
                    )
                opened = True
                async for data in sse_data(response.aiter_bytes()):
                    for event in translator.feed(data):
                        yield event
                        if isinstance(event, FinishEvent):
                            return
        except httpx.TimeoutException:
            if not opened:
                raise BackendTimeout("Upstream request timed out") from None
            yield ErrorEvent(message="Upstream timed out mid-stream", timeout=True)
        except httpx.RequestError:
            if not opened:
                raise BackendError("Upstream request failed") from None
            yield ErrorEvent(message="Upstream connection failed mid-stream")

    def _headers(self) -> dict[str, str]:
        return {"x-api-key": self._api_key, "anthropic-version": _API_VERSION}


class _StreamTranslator:
    """Turns one stream's Anthropic events into core events. Holds that stream's state."""

    def __init__(self) -> None:
        self._tools: dict[int, int] = {}  # content block index -> tool call index
        self._settled: set[int] = set()  # calls whose arguments are final
        self._stopped: set[int] = set()  # calls whose content block has stopped
        self._prompt_tokens: int | None = None
        self._completion_tokens: int | None = None
        self._stop_reason: str | None = None

    def feed(self, data: bytes) -> list[StreamEvent]:
        # Anthropic repeats each event's name inside its JSON, so the SSE event: lines add nothing.
        try:
            return self._translate(json.loads(data))
        except (AttributeError, KeyError, TypeError, ValueError):
            return [ErrorEvent(message="Upstream sent a malformed stream event")]

    def partial_usage(self) -> list[StreamEvent]:
        """The counts seen so far, as a usage event. Called on each message_start and message_delta.

        Anthropic's counts are cumulative, so the latest ones are the tokens generated so far.
        Empty until both are known: message_start carries both, so this is empty only
        when no message_start has been read yet.
        """
        if self._prompt_tokens is None or self._completion_tokens is None:
            return []
        usage = Usage(prompt_tokens=self._prompt_tokens, completion_tokens=self._completion_tokens)
        return [UsageEvent(usage=usage)]

    def _translate(self, event: Any) -> list[StreamEvent]:
        match event["type"]:
            case "message_start":
                self._read_usage(event["message"])
                return self.partial_usage()
            case "content_block_stop":
                index = self._tools.get(event["index"])
                if index is not None:
                    self._stopped.add(index)
                return []
            case "content_block_start":
                # A stopped call is done once a later block starts. A call cut off by the token
                # limit has no later block, so it never gets {}, even if its block stop arrived.
                settled = self._settle_empty(sorted(self._stopped))
                block = event["content_block"]
                if block["type"] != "tool_use":
                    return settled
                index = self._tools[event["index"]] = len(self._tools)
                return [*settled, ToolCallStart(index=index, id=block["id"], name=block["name"])]
            case "content_block_delta":
                return self._translate_delta(event["index"], event["delta"])
            case "message_delta":
                self._read_usage(event)
                self._stop_reason = event["delta"].get("stop_reason")
                return self.partial_usage()
            case "message_stop":
                return self._finish()
            case "error":
                logger.warning("upstream stream error %s", _error_detail(event))
                return [ErrorEvent(message="Upstream reported an error mid-stream")]
        # Pings, thinking, and event types added later carry nothing we use.
        return []

    def _translate_delta(self, block_index: int, delta: Any) -> list[StreamEvent]:
        if delta["type"] == "text_delta" and delta["text"] != "":
            return [TextDelta(text=delta["text"])]
        if delta["type"] == "input_json_delta" and delta["partial_json"] != "":
            index = self._tools.get(block_index)
            if index is not None:
                self._settled.add(index)
                return [ToolCallArgumentsDelta(index=index, arguments=delta["partial_json"])]
        return []

    def _settle_empty(self, finished: list[int]) -> list[StreamEvent]:
        # A finished call with no arguments gets {}. Each call gets it once.
        empty = [index for index in finished if index not in self._settled]
        self._settled.update(empty)
        return [ToolCallArgumentsDelta(index=index, arguments="{}") for index in empty]

    def _read_usage(self, holder: Any) -> None:
        # Counts are cumulative, so the latest one wins.
        usage = holder.get("usage") or {}
        self._prompt_tokens = usage.get("input_tokens", self._prompt_tokens)
        self._completion_tokens = usage.get("output_tokens", self._completion_tokens)

    def _finish(self) -> list[StreamEvent]:
        reason = _FINISH_REASONS.get(self._stop_reason) if self._stop_reason else None
        # A call cut off by length is not finished, so it gets no {}.
        events = self._settle_empty(list(self._tools.values())) if reason == "tool_calls" else []
        return [*events, FinishEvent(finish_reason=reason)]


def _log_upstream_error(response: httpx.Response) -> None:
    """Log Anthropic's error type and message for operators. Never logs the request or the key."""
    try:
        detail = _error_detail(response.json())
    except ValueError:
        detail = _NO_DETAIL
    logger.warning("upstream status=%s %s", response.status_code, detail)


def _error_detail(body: Any) -> str:
    try:
        return f"{body['error']['type']}: {body['error']['message']}"[:300]
    except (KeyError, TypeError):
        return _NO_DETAIL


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
                {
                    "type": "tool_use",
                    "id": part.id,
                    "name": part.name,
                    "input": part.arguments or {},
                }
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


def _reported_usage(reply: dict[str, object]) -> Usage | None:
    """The usage a reply reports, when both counts are whole and not negative. Else None."""
    usage = reply.get("usage")
    if not isinstance(usage, dict):
        return None
    prompt, completion = usage.get("input_tokens"), usage.get("output_tokens")
    if not (isinstance(prompt, int) and isinstance(completion, int)):
        return None
    if prompt < 0 or completion < 0:
        return None
    return Usage(prompt_tokens=prompt, completion_tokens=completion)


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
    stop = reply.get("stop_reason")
    finish_reason = _FINISH_REASONS.get(stop) if isinstance(stop, str) else None
    parts: list[Part] = [TextPart(text=text)]
    for block in content:
        if isinstance(block, dict) and block.get("type") == "tool_use":
            tool_id, name, arguments = block.get("id"), block.get("name"), block.get("input")
            if not (
                isinstance(tool_id, str) and isinstance(name, str) and isinstance(arguments, dict)
            ):
                raise BackendError("Upstream tool call was malformed")
            # Empty input on a call that did not finish normally means its arguments never arrived.
            incomplete = not arguments and finish_reason != "tool_calls"
            parts.append(
                ToolCallPart(id=tool_id, name=name, arguments=None if incomplete else arguments)
            )

    return Response(
        id=reply_id,
        model=model,
        created=int(time.time()),
        message=Message(role="assistant", parts=parts),
        finish_reason=finish_reason,
        usage=Usage(prompt_tokens=prompt, completion_tokens=completion),
    )
