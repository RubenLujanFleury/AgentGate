"""OpenAI-compatible routes: POST /v1/chat/completions and GET /v1/models.

The routes take a completion function rather than a backend, so this package
does not import backends/. The gateway pipeline plugs in at that seam later.
"""

from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Depends

from agentgate.api.openai.auth import bearer_auth
from agentgate.api.openai.schemas import ChatRequest, ChatResponse
from agentgate.api.openai.translate import to_core_request, to_wire_response
from agentgate.core.types import Request, Response

Complete = Callable[[Request], Awaitable[Response]]


def openai_router(complete: Complete, served_models: tuple[str, ...], api_key: str) -> APIRouter:
    router = APIRouter(dependencies=[Depends(bearer_auth(api_key))])

    @router.post("/v1/chat/completions")
    async def chat_completions(body: ChatRequest) -> ChatResponse:
        reply = await complete(to_core_request(body))
        return to_wire_response(reply)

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
