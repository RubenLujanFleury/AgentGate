"""
FastAPI app: GET /health, GET /version, and the OpenAI-compatible routes.
"""

import logging
import uuid

from fastapi import FastAPI
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from agentgate.api.openai.errors import install_openai_error_handlers
from agentgate.api.openai.routes import openai_router
from agentgate.backends.base import Backend
from agentgate.config import Settings
from agentgate.observability import NoopRecorder, Recorder
from agentgate.session.conversations import ConversationStore, MemoryConversationStore
from agentgate.storage.ledger import InMemoryLedger, Ledger

logger = logging.getLogger("agentgate.access")


def create_app(
    settings: Settings,
    backend: Backend,
    served_models: tuple[str, ...] = (),
    ledger: Ledger | None = None,
    fallback: Backend | None = None,
    recorder: Recorder | None = None,
    conversations: ConversationStore | None = None,
) -> FastAPI:
    """Build the FastAPI app from the given settings and backend.

    Contract:
    - Takes settings and a backend as arguments. Does not read the environment or globals.
    - `fallback`, when given, is tried after the primary's retries run out (resilience/retry.py).
    - Writes one ledger row per chat request. Defaults to an in-memory ledger.
    - GET /health returns 200 while the process is up, with body {"status": "ok"}.
    - GET /version returns 200 with body {"message": settings.commit_hash}.
    - Every response carries x-request-id, and every request logs one line with it.
    - `recorder` gets the spans for each request (default: no-op). See observability/.
    - `conversations` keeps the fingerprint -> conversation ID map (default: in memory).
      Conversation identity needs OBSERVABILITY=on and settings.trace_hash_key (ADR 0012).

    Failure modes: mapped to OpenAI error envelopes (api/openai/errors.py).

    Learn: FastAPI application factories; middleware; FastAPI's TestClient.
    """

    app = FastAPI()
    app.state.recorder = recorder if recorder is not None else NoopRecorder()

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/version")
    def version() -> dict[str, str]:
        return {"message": settings.commit_hash}

    recorder = recorder if recorder is not None else NoopRecorder()
    backends = (backend,) if fallback is None else (backend, fallback)
    # Conversation identity runs only with observability on and a key (ADR 0012).
    identity_key = settings.trace_hash_key if settings.observability == "on" else None
    app.include_router(
        openai_router(
            backends,
            served_models,
            settings.gateway_api_key,
            ledger if ledger is not None else InMemoryLedger(),
            recorder if recorder is not None else NoopRecorder(),
            hash_key=identity_key.encode() if identity_key else None,
            conversations=(
                (
                    conversations
                    if conversations is not None
                    else MemoryConversationStore(ttl=settings.conversation_idle_ttl_seconds)
                )
                if identity_key
                else None
            ),
        )
    )
    install_openai_error_handlers(app)

    app.add_middleware(_RequestIdMiddleware, recorder=recorder)
    return app


class _RequestIdMiddleware:
    """Gives each HTTP request an id, sends it as x-request-id, and logs one line per request.

    Pure ASGI on purpose. Starlette's BaseHTTPMiddleware sends the response through its own
    send, so a client that stops reading blocks that send and a cut stream never ends.
    """

    def __init__(self, app: ASGIApp, recorder: Recorder) -> None:
        self.app = app
        self._recorder = recorder

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        rid = uuid.uuid4().hex
        # The chat route reads this from request.state for its ledger row.
        scope.setdefault("state", {})["request_id"] = rid

        # One span per request. It stays open until the response body ends, so a stream's
        # span is its child and the request span covers the stream's lifetime too.
        # A W3C traceparent header continues the caller's trace. A missing or malformed one starts
        # a new trace. The recorder decides what the header means.
        traceparent = next(
            (value.decode("latin-1") for name, value in scope["headers"] if name == b"traceparent"),
            None,
        )
        with self._recorder.span(
            "request",
            {"request.id": rid, "http.request.method": scope["method"]},
            traceparent=traceparent,
        ) as span:
            # The chat route sets conversation.id on this span.
            scope["state"]["request_span"] = span

            async def send_with_id(message: Message) -> None:
                if message["type"] == "http.response.start":
                    headers = [*message.get("headers", []), (b"x-request-id", rid.encode())]
                    message["headers"] = headers
                    span.set_attribute("http.response.status_code", message["status"])
                    logger.info(
                        "%s %s %s request_id=%s",
                        scope["method"],
                        scope["path"],
                        message["status"],
                        rid,
                    )
                await send(message)

            await self.app(scope, receive, send_with_id)
