"""OpenAI-compatible routes: POST /v1/chat/completions and GET /v1/models.

The routes take completion functions rather than a backend, so this package
does not import backends/. The gateway pipeline plugs in at that seam later.
"""

import time
from collections.abc import AsyncGenerator, Awaitable, Callable

from fastapi import APIRouter, Depends
from fastapi import Request as HttpRequest
from fastapi.responses import StreamingResponse

from agentgate.api.openai.auth import bearer_auth
from agentgate.api.openai.errors import backend_status
from agentgate.api.openai.schemas import ChatRequest, ChatResponse
from agentgate.api.openai.streaming import chat_completion_sse
from agentgate.api.openai.translate import to_core_request, to_wire_response
from agentgate.core.errors import BackendError, RequestRejected
from agentgate.core.stream import ErrorEvent, StreamEvent
from agentgate.core.types import Request, Response, Usage
from agentgate.storage.ledger import Ledger, LedgerRow

Complete = Callable[[Request], Awaitable[Response]]
Stream = Callable[[Request], AsyncGenerator[StreamEvent, None]]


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

        async def record(status: int, usage: Usage | None, served_model: str | None) -> None:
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
                    time_to_first_token_ms=None,
                    fallback_used=False,
                    partial=False,
                )
            )

        status = 500
        reply: Response | None = None
        streaming = False
        try:
            request = to_core_request(body)
            if body.stream:
                events = stream(request)
                # Nothing is sent until the first event, so a failure up to here can still
                # be a normal JSON error with its own status.
                first = await anext(events)
                if isinstance(first, ErrorEvent):
                    await events.aclose()
                    raise BackendError(first.message)
                streaming = True
                return StreamingResponse(
                    chat_completion_sse(
                        first,
                        events,
                        completion_id=f"chatcmpl-{request_id}",
                        model=body.model,
                        include_usage=bool(
                            body.stream_options and body.stream_options.include_usage
                        ),
                        on_end=lambda status, usage: record(status, usage, body.model),
                    ),
                    media_type="text/event-stream",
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
                    status, reply.usage if reply else None, reply.model if reply else None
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
