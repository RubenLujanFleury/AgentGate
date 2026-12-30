"""OpenAI-compatible routes: POST /v1/chat/completions and GET /v1/models.

The routes take the backends in the order they are tried. The first one is the
primary, and any others are fallbacks (resilience/retry.py). This package imports
only the Backend protocol from backends/.
"""

import logging
import time
import uuid
from collections.abc import AsyncGenerator, Sequence
from contextlib import AbstractContextManager

from fastapi import APIRouter, Depends
from fastapi import Request as HttpRequest
from fastapi.responses import StreamingResponse

from agentgate.api.openai.auth import bearer_auth
from agentgate.api.openai.errors import backend_status
from agentgate.api.openai.schemas import ChatRequest, ChatResponse
from agentgate.api.openai.streaming import CancellingStreamingResponse, chat_completion_sse
from agentgate.api.openai.translate import to_core_request, to_wire_response
from agentgate.backends.base import Backend
from agentgate.core.errors import BackendError, BackendTimeout, ModelUnavailable, RequestRejected
from agentgate.core.stream import (
    ErrorEvent,
    StreamEvent,
    TextDelta,
    ToolCallArgumentsDelta,
    ToolCallStart,
    UsageEvent,
)
from agentgate.core.types import Request, Response, Usage
from agentgate.observability.gateway_metrics import UNKNOWN_MODEL, RequestSample, record_request
from agentgate.observability.recorder import AttributeValue, NoopRecorder, Recorder, Span
from agentgate.resilience.retry import Attempts
from agentgate.session.conversations import ConversationStore
from agentgate.session.fingerprint import fingerprint
from agentgate.storage.ledger import Ledger, LedgerRow

logger = logging.getLogger("agentgate.stream")


def _sum_usage(*usages: Usage | None) -> Usage | None:
    """Add up the usage of each attempt. None means that attempt reported nothing."""
    reported = [usage for usage in usages if usage is not None]
    if not reported:
        return None
    return Usage(
        prompt_tokens=sum(usage.prompt_tokens for usage in reported),
        completion_tokens=sum(usage.completion_tokens for usage in reported),
    )


class _ReplyBuilder:
    """Rebuilds the assistant message from a stream's events, for the conversation fingerprint."""

    def __init__(self) -> None:
        self._text: list[str] = []
        self._calls: dict[int, dict[str, object]] = {}

    def add(self, event: StreamEvent) -> None:
        if isinstance(event, TextDelta):
            self._text.append(event.text)
        elif isinstance(event, ToolCallStart):
            self._calls[event.index] = {
                "id": event.id,
                "type": "function",
                "function": {"name": event.name, "arguments": ""},
            }
        elif isinstance(event, ToolCallArgumentsDelta) and event.index in self._calls:
            # Bookkeeping only: a stray fragment must not cut the client's stream.
            function = self._calls[event.index]["function"]
            assert isinstance(function, dict)
            function["arguments"] = f"{function['arguments']}{event.arguments}"

    def message(self) -> dict[str, object]:
        message: dict[str, object] = {"role": "assistant", "content": "".join(self._text)}
        if self._calls:
            message["tool_calls"] = [self._calls[index] for index in sorted(self._calls)]
        return message


class _Tap:
    """Feeds the reply builder from the backend stream.

    This is a class, not a generator: a generator that was never started ignores aclose(), so a
    client that leaves before the head events are used up would leave the upstream stream open.
    """

    def __init__(self, events: AsyncGenerator[StreamEvent, None], builder: _ReplyBuilder) -> None:
        self._events = events
        self._builder = builder

    async def __anext__(self) -> StreamEvent:
        event = await anext(self._events)
        self._builder.add(event)
        return event

    async def aclose(self) -> None:
        await self._events.aclose()


def _set_reply_attributes(span: Span, reply: Response) -> None:
    span.set_attribute("gen_ai.usage.input_tokens", reply.usage.prompt_tokens)
    span.set_attribute("gen_ai.usage.output_tokens", reply.usage.completion_tokens)
    if reply.finish_reason is not None:
        span.set_attribute("gen_ai.response.finish_reason", reply.finish_reason)


def openai_router(
    backends: Sequence[Backend],
    served_models: tuple[str, ...],
    api_key: str,
    ledger: Ledger,
    recorder: Recorder | None = None,
    hash_key: bytes | None = None,
    conversations: ConversationStore | None = None,
) -> APIRouter:
    recorder = recorder if recorder is not None else NoopRecorder()
    router = APIRouter(dependencies=[Depends(bearer_auth(api_key, recorder))])

    @router.post("/v1/chat/completions", response_model=ChatResponse)
    async def chat_completions(
        body: ChatRequest, http_request: HttpRequest
    ) -> ChatResponse | StreamingResponse:
        # Exactly one ledger row per request, including failed ones. Requests that fail
        # auth or body validation never reach this function, so they get no row yet.
        started = time.perf_counter()
        request_id: str = http_request.state.request_id
        first_token_ms: float | None = None
        attempts = Attempts(backends)
        # Usage from every attempt that failed before its first chunk. Each one was billed
        # upstream, so the row adds it to the answering attempt's usage.
        failed_usage: Usage | None = None
        # When the first backend call started. Set just before attempts.run.
        upstream_started: float | None = None
        # The exception class name of a failed request, for gateway.errors.
        error_type: str | None = None
        # Conversation identity (ADR 0012). Stays None when it is off.
        conversation_id: str | None = None
        history: list[dict[str, object]] = []
        reply_builder = _ReplyBuilder()

        async def record(
            status: int,
            usage: Usage | None,
            served_model: str | None,
            partial: bool,
            outcome: str | None = None,
            failure: str | None = None,
        ) -> None:
            answered_by = backends[attempts.index]
            total = _sum_usage(failed_usage, usage)
            latency_ms = (time.perf_counter() - started) * 1000
            record_request(
                recorder,
                RequestSample(
                    model=body.model if body.model in served_models else UNKNOWN_MODEL,
                    status=status,
                    latency_ms=latency_ms,
                    overhead_ms=(
                        (upstream_started - started) * 1000
                        if upstream_started is not None
                        else latency_ms
                    ),
                    ttft_ms=first_token_ms,
                    input_tokens=total.prompt_tokens if total else None,
                    output_tokens=total.completion_tokens if total else None,
                    error_type=(
                        outcome if outcome is not None else (failure or error_type)
                    ),
                ),
            )
            await ledger.record(
                LedgerRow(
                    request_id=request_id,
                    key_id=None,
                    ingress_format="openai",
                    requested_model=body.model,
                    served_model=served_model,
                    backend=answered_by.name,
                    status=status,
                    input_tokens=total.prompt_tokens if total else None,
                    output_tokens=total.completion_tokens if total else None,
                    cost=None,
                    total_latency_ms=latency_ms,
                    time_to_first_token_ms=first_token_ms,
                    fallback_used=attempts.index > 0,
                    partial=partial,
                    outcome=outcome,
                )
            )

        async def claim_conversation(messages: list[dict[str, object]]) -> str:
            # A request with no assistant message starts a conversation. Otherwise the
            # fingerprint of its history up to the last assistant message is claimed, so only
            # the first request that presents it continues the conversation.
            assert hash_key is not None and conversations is not None
            last = max(
                (i for i, m in enumerate(messages) if m["role"] == "assistant"), default=None
            )
            if last is not None:
                try:
                    claimed = await conversations.claim(fingerprint(hash_key, messages[: last + 1]))
                    if claimed is not None:
                        return claimed
                except Exception:
                    # Identity is recorded, not served. A store outage starts a new conversation.
                    logger.exception("conversation lookup failed request_id=%s", request_id)
            return uuid.uuid4().hex

        async def remember_reply(reply_message: dict[str, object]) -> None:
            # Only the fingerprint is stored. A store outage must not fail the answer.
            if hash_key is None or conversations is None or conversation_id is None:
                return
            # The reply carries the name of the assistant this conversation is with: the most
            # recent named assistant message in the request. A client that echoes it matches.
            named = [m["name"] for m in history if m["role"] == "assistant" and m.get("name")]
            name = named[-1] if named else None
            if name is not None:
                reply_message = {**reply_message, "name": name}
            try:
                await conversations.remember(
                    fingerprint(hash_key, [*history, reply_message]), conversation_id
                )
            except Exception:
                logger.exception("conversation store failed request_id=%s", request_id)

        def backend_span(backend: Backend) -> AbstractContextManager[Span]:
            return recorder.span(
                "backend.call",
                {
                    "request.id": request_id,
                    "gen_ai.system": backend.name,
                    "gen_ai.request.model": body.model,
                },
            )

        async def complete_once(backend: Backend, request: Request) -> Response:
            # A plain reply that cannot be used was still billed. Its usage joins the row.
            nonlocal failed_usage
            with backend_span(backend) as span:
                try:
                    reply = await backend.complete(request)
                except BackendError as exc:
                    failed_usage = _sum_usage(failed_usage, exc.usage)
                    raise
                _set_reply_attributes(span, reply)
                return reply

        async def open_stream(
            backend: Backend, request: Request
        ) -> tuple[AsyncGenerator[StreamEvent, None], list[StreamEvent]]:
            # Reads up to the first content event. Nothing is sent before then, so a failure
            # here can still be retried or become a normal JSON error. The backend span ends
            # here too: the stream's own span covers the rest of the stream.
            nonlocal failed_usage, first_token_ms
            with backend_span(backend):
                events = backend.stream(request)
                # Usage events may come first; they are held and replayed into the stream.
                head: list[StreamEvent] = []
                attempt_usage: Usage | None = None
                try:
                    first = await anext(events)
                    while isinstance(first, UsageEvent):
                        attempt_usage = first.usage
                        head.append(first)
                        first = await anext(events)
                    if isinstance(first, ErrorEvent):
                        await events.aclose()
                        if first.timeout:
                            raise BackendTimeout(first.message)
                        raise BackendError(first.message)
                except BaseException:
                    # This attempt failed, or the request was cancelled, but the usage reported
                    # so far was still billed. It joins the row.
                    failed_usage = _sum_usage(failed_usage, attempt_usage)
                    raise
                if isinstance(first, TextDelta | ToolCallStart):
                    first_token_ms = (time.perf_counter() - started) * 1000
                head.append(first)
                return events, head

        def stream_span_attributes() -> dict[str, AttributeValue]:
            attributes: dict[str, AttributeValue] = {
                "request.id": request_id,
                "gen_ai.system": backends[attempts.index].name,
                "gen_ai.request.model": body.model,
            }
            if first_token_ms is not None:
                attributes["time_to_first_token_ms"] = first_token_ms
            return attributes

        async def record_stream(
            status: int,
            usage: Usage | None,
            partial: bool,
            outcome: str | None,
            failure: str | None,
        ) -> None:
            # The client already has its answer, so a ledger outage must not cut the stream.
            try:
                await record(status, usage, body.model, partial, outcome, failure)
            except Exception:
                logger.exception("ledger write failed for stream request_id=%s", request_id)
            # A cut reply is not remembered: the client would never send its history back whole.
            if status == 200 and not partial:
                await remember_reply(reply_builder.message())

        status = 500
        reply: Response | None = None
        streaming = False
        try:
            # Checked before any upstream call. The fallback serves the same model name, so
            # no backend is tried for a model this gateway does not serve.
            if body.model not in served_models:
                raise ModelUnavailable(body.model)
            request = to_core_request(body)
            if hash_key is not None and conversations is not None:
                history = [m.model_dump(exclude_none=True) for m in body.messages]
                conversation_id = await claim_conversation(history)
                http_request.state.request_span.set_attribute("conversation.id", conversation_id)
            if body.stream:
                upstream_started = time.perf_counter()
                events, head = await attempts.run(
                    request, lambda backend: open_stream(backend, request)
                )
                for event in head:
                    reply_builder.add(event)
                streaming = True
                completion_id = f"chatcmpl-{request_id}"
                return CancellingStreamingResponse(
                    chat_completion_sse(
                        head,
                        _Tap(events, reply_builder),
                        completion_id=completion_id,
                        model=body.model,
                        include_usage=bool(
                            body.stream_options and body.stream_options.include_usage
                        ),
                        on_end=record_stream,
                        is_disconnected=http_request.is_disconnected,
                        recorder=recorder,
                        span_attributes=stream_span_attributes(),
                    ),
                    media_type="text/event-stream",
                    completion_id=completion_id,
                )
            upstream_started = time.perf_counter()
            reply = await attempts.run(request, lambda backend: complete_once(backend, request))
            status = 200
            wire = to_wire_response(reply)
            await remember_reply(wire.choices[0].message.model_dump(exclude_none=True))
            return wire
        except RequestRejected as exc:
            status, error_type = 400, type(exc).__name__
            raise
        except ModelUnavailable as exc:
            status, error_type = 404, type(exc).__name__
            raise
        except BackendError as exc:
            status, error_type = backend_status(exc), type(exc).__name__
            raise
        except Exception:
            # A bug, not an upstream failure. Counted so the error rate does not miss it.
            status, error_type = 500, "internal"
            raise
        finally:
            # An open stream writes its own row when it ends.
            if not streaming:
                await record(
                    status,
                    reply.usage if reply else None,
                    reply.model if reply else None,
                    partial=False,
                )

    @router.get("/v1/models")
    def list_models() -> dict[str, object]:
        return {
            "object": "list",
            "data": [
                {"id": name, "object": "model", "created": 0, "owned_by": "agentgate"}
                for name in served_models
            ],
        }

    return router
