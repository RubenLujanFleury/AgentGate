"""OpenAI-compatible routes: POST /v1/chat/completions and GET /v1/models.

The routes take completion functions rather than a backend, so this package
does not import backends/. The gateway pipeline plugs in at that seam later.
"""

import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable

from fastapi import APIRouter, Depends
from fastapi import Request as HttpRequest
from fastapi.responses import StreamingResponse

from agentgate.api.openai.auth import bearer_auth
from agentgate.api.openai.errors import backend_status
from agentgate.api.openai.schemas import ChatRequest, ChatResponse
from agentgate.api.openai.streaming import CancellingStreamingResponse, chat_completion_sse
from agentgate.api.openai.translate import to_core_request, to_wire_response
from agentgate.core.errors import BackendError, RequestRejected
from agentgate.core.stream import ErrorEvent, StreamEvent, TextDelta, ToolCallStart, UsageEvent
from agentgate.core.types import Request, Response, Usage
from agentgate.storage.ledger import Ledger, LedgerRow

Complete = Callable[[Request], Awaitable[Response]]
Stream = Callable[[Request], AsyncGenerator[StreamEvent, None]]

logger = logging.getLogger("agentgate.stream")


def openai_router(
    complete: Complete,
    stream: Stream,
    served_models: tuple[str, ...],
    api_key: str,
    ledger: Ledger,
    backend_name: str,
) -> APIRouter:
    router = APIRouter(dependencies=[Depends(bearer_auth(api_key))])

    @router.post("/v1/chat/completions", response_model=ChatResponse)
    async def chat_completions(
        body: ChatRequest, http_request: HttpRequest
    ) -> ChatResponse | StreamingResponse:
        # Exactly one ledger row per request, including failed ones. Requests that fail
        # auth or body validation never reach this function, so they get no row yet.
        started = time.perf_counter()
        request_id: str = http_request.state.request_id
        first_token_ms: float | None = None

        async def record(
            status: int, usage: Usage | None, served_model: str | None, partial: bool
        ) -> None:
            await ledger.record(
                LedgerRow(
                    request_id=request_id,
                    key_id=None,
                    ingress_format="openai",
                    requested_model=body.model,
                    served_model=served_model,
                    backend=backend_name,
                    status=status,
                    input_tokens=usage.prompt_tokens if usage else None,
                    output_tokens=usage.completion_tokens if usage else None,
                    cost=None,
                    total_latency_ms=(time.perf_counter() - started) * 1000,
                    time_to_first_token_ms=first_token_ms,
                    fallback_used=False,
                    partial=partial,
                )
            )

        async def record_stream(status: int, usage: Usage | None, partial: bool) -> None:
            # The client already has its answer, so a ledger outage must not cut the stream.
            try:
                await record(status, usage, body.model, partial)
            except Exception:
                logger.exception("ledger write failed for stream request_id=%s", request_id)

        status = 500
        reply: Response | None = None
        streaming = False
        # Usage the upstream sent before its first content event.
        pre_usage: Usage | None = None
        try:
            request = to_core_request(body)
            if body.stream:
                events = stream(request)
                # Nothing is sent until the first content event, so a failure up to here can
                # still be a normal JSON error with its own status. Usage events may come
                # first; they are held and replayed into the stream.
                head: list[StreamEvent] = []
                first = await anext(events)
                while isinstance(first, UsageEvent):
                    pre_usage = first.usage
                    head.append(first)
                    first = await anext(events)
                if isinstance(first, ErrorEvent):
                    await events.aclose()
                    raise BackendError(first.message)
                if isinstance(first, TextDelta | ToolCallStart):
                    first_token_ms = (time.perf_counter() - started) * 1000
                head.append(first)
                streaming = True
                completion_id = f"chatcmpl-{request_id}"
                return CancellingStreamingResponse(
                    chat_completion_sse(
                        head,
                        events,
                        completion_id=completion_id,
                        model=body.model,
                        include_usage=bool(
                            body.stream_options and body.stream_options.include_usage
                        ),
                        on_end=record_stream,
                        is_disconnected=http_request.is_disconnected,
                    ),
                    media_type="text/event-stream",
                    completion_id=completion_id,
                )
            reply = await complete(request)
            status = 200
            return to_wire_response(reply)
        except RequestRejected:
            status = 400
            raise
        except BackendError as exc:
            status = backend_status(exc)
            raise
        finally:
            # An open stream writes its own row when it ends.
            if not streaming:
                await record(
                    status,
                    reply.usage if reply else pre_usage,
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
