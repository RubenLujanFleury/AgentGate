"""
FastAPI app: GET /health, GET /version, and the OpenAI-compatible routes.
"""

import logging
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import Response
from starlette.middleware.base import RequestResponseEndpoint

from agentgate.api.openai.errors import install_openai_error_handlers
from agentgate.api.openai.routes import openai_router
from agentgate.backends.base import Backend
from agentgate.config import Settings
from agentgate.storage.ledger import InMemoryLedger, Ledger

logger = logging.getLogger("agentgate.access")


def create_app(
    settings: Settings,
    backend: Backend,
    served_models: tuple[str, ...] = (),
    ledger: Ledger | None = None,
    backend_name: str = "unknown",
) -> FastAPI:
    """Build the FastAPI app from the given settings and backend.

    Contract:
    - Takes settings and a backend as arguments. Does not read the environment or globals.
    - Writes one ledger row per chat request. Defaults to an in-memory ledger.
    - GET /health returns 200 while the process is up, with body {"status": "ok"}.
    - GET /version returns 200 with body {"message": settings.commit_hash}.
    - Every response carries x-request-id, and every request logs one line with it.

    Failure modes: mapped to OpenAI error envelopes (api/openai/errors.py).

    Learn: FastAPI application factories; middleware; FastAPI's TestClient.
    """

    app = FastAPI()

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/version")
    def version() -> dict[str, str]:
        return {"message": settings.commit_hash}

    app.include_router(
        openai_router(
            backend.complete,
            served_models,
            settings.gateway_api_key,
            ledger if ledger is not None else InMemoryLedger(),
            backend_name,
        )
    )
    install_openai_error_handlers(app)

    @app.middleware("http")
    async def request_id(request: Request, call_next: RequestResponseEndpoint) -> Response:
        rid = uuid.uuid4().hex
        request.state.request_id = rid  # the chat route reads this for its ledger row
        response = await call_next(request)
        response.headers["x-request-id"] = rid
        logger.info(
            "%s %s %s request_id=%s",
            request.method,
            request.url.path,
            response.status_code,
            rid,
        )
        return response

    return app
