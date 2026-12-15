"""OpenAI-compatible routes: POST /v1/chat/completions and GET /v1/models.

The routes take a completion function rather than a backend, so this package
does not import backends/. The gateway pipeline plugs in at that seam later.
"""

import time
from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Depends
from fastapi import Request as HttpRequest

from agentgate.api.openai.auth import bearer_auth
from agentgate.api.openai.errors import backend_status
from agentgate.api.openai.schemas import ChatRequest, ChatResponse
from agentgate.api.openai.translate import to_core_request, to_wire_response
from agentgate.core.errors import BackendError, RequestRejected
from agentgate.core.types import Request, Response
from agentgate.storage.ledger import Ledger, LedgerRow

Complete = Callable[[Request], Awaitable[Response]]


def openai_router(
    complete: Complete,
    served_models: tuple[str, ...],
    api_key: str,
    ledger: Ledger,
    backend_name: str,
) -> APIRouter:
    router = APIRouter(dependencies=[Depends(bearer_auth(api_key))])

    @router.post("/v1/chat/completions")
    async def chat_completions(body: ChatRequest, http_request: HttpRequest) -> ChatResponse:
        # Exactly one ledger row per request, including failed ones. Requests that fail
        # auth or body validation never reach this function, so they get no row yet.
        started = time.perf_counter()
        status = 500
        reply: Response | None = None
        try:
            reply = await complete(to_core_request(body))
            status = 200
            return to_wire_response(reply)
        except RequestRejected:
            status = 400
            raise
        except BackendError as exc:
            status = backend_status(exc)
            raise
        finally:
            await ledger.record(
                LedgerRow(
                    request_id=http_request.state.request_id,
                    key_id=None,
                    ingress_format="openai",
                    requested_model=body.model,
                    served_model=reply.model if reply else None,
                    backend=backend_name,
                    status=status,
                    input_tokens=reply.usage.prompt_tokens if reply else None,
                    output_tokens=reply.usage.completion_tokens if reply else None,
                    cost=None,
                    total_latency_ms=(time.perf_counter() - started) * 1000,
                    time_to_first_token_ms=None,
                    fallback_used=False,
                    partial=False,
                )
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
