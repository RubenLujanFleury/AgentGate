"""Live checks against a real Redis server. Skipped unless REDIS_URL is set (ADR 0010).

    REDIS_URL=redis://localhost:6379/0 uv run pytest tests/live/test_redis_live.py -q

The restart check (a pending call survives `docker restart`) is run by hand; see the PR.
"""

import asyncio
import os
import time
from uuid import uuid4

import pytest
import redis.asyncio

from agentgate.session.redis_store import RedisSessionStore

pytestmark = pytest.mark.skipif(
    not os.environ.get("REDIS_URL"),
    reason="live Redis test: set REDIS_URL to run",
)


def test_pending_call_is_readable_from_a_new_connection() -> None:
    namespace = f"live-{uuid4().hex}"

    async def scenario() -> None:
        writer = redis.asyncio.from_url(os.environ["REDIS_URL"])
        try:
            await RedisSessionStore(writer, namespace=namespace).add_pending(
                "conv-1", "call-1", "x"
            )
        finally:
            await writer.aclose()

        reader = redis.asyncio.from_url(os.environ["REDIS_URL"])
        try:
            store = RedisSessionStore(reader, namespace=namespace)
            assert await store.get_pending("conv-1", "call-1") == "x"
        finally:
            await reader.aclose()

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)


def test_key_past_its_ttl_is_gone_from_live_redis() -> None:
    namespace = f"live-{uuid4().hex}"

    async def scenario() -> None:
        client = redis.asyncio.from_url(os.environ["REDIS_URL"])
        try:
            store = RedisSessionStore(
                client, namespace=namespace, pending_ttl=0.1, grace=0.1, clock=time.time
            )
            await store.add_pending("conv-1", "call-1", "x")

            await asyncio.sleep(0.6)

            assert await store.get_pending("conv-1", "call-1") is None
            assert await store.sweep_expired() == []
        finally:
            await client.aclose()

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)
