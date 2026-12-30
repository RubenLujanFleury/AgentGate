"""Entry point: `python -m agentgate`. Used by `make run` and the Dockerfile.

Not in the planning doc's tree. Added because uvicorn needs a runnable entry,
and create_app takes settings and a backend as arguments, so something has to build them.

"""

import logging
import os

import redis.asyncio
import uvicorn

from agentgate.api.app import create_app
from agentgate.backends.registry import build_backend, build_fallback
from agentgate.config import Settings, load_settings
from agentgate.observability import make_recorder
from agentgate.session.conversations import (
    ConversationStore,
    MemoryConversationStore,
    RedisConversationStore,
)
from agentgate.storage.postgres import PostgresLedger


def _conversation_store(settings: Settings) -> ConversationStore:
    """Redis when SESSION_STORE=redis, so every gateway instance sees the same conversations."""
    ttl = settings.conversation_idle_ttl_seconds
    if settings.session_store == "redis" and settings.redis_url is not None:
        return RedisConversationStore(redis.asyncio.from_url(settings.redis_url), ttl=ttl)
    return MemoryConversationStore(ttl=ttl)


def main() -> None:
    """Load settings from os.environ, build the app, and serve it on 0.0.0.0:8000.

    Contract: serves until stopped. Host and port are fixed for Week 1.

    Learn: uvicorn's programmatic API (uvicorn.run).
    """
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = load_settings(os.environ)
    app = create_app(
        settings,
        build_backend(settings),
        served_models=settings.served_models,
        ledger=PostgresLedger(settings.database_url),
        fallback=build_fallback(settings),
        recorder=make_recorder(settings.observability, settings.otel_endpoint),
        conversations=_conversation_store(settings),
    )
    uvicorn.run(app, port=8000, host="0.0.0.0", log_level="info")


if __name__ == "__main__":
    main()
