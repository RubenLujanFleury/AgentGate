"""Specs for the fingerprint -> conversation store (ADR 0012, single claim).

Runs against memory and against RedisConversationStore over fakeredis, so make check needs no
Redis server. The redis-live case runs the same specs against REDIS_URL and is skipped unless
that is set:
    REDIS_URL=redis://127.0.0.1:6399/0 uv run pytest tests/unit/test_conversation_store.py -q
"""

import asyncio
import os
from collections.abc import Callable, Coroutine
from typing import Any
from uuid import uuid4

import fakeredis
import pytest
import redis.asyncio

from agentgate.session.conversations import (
    ConversationStore,
    MemoryConversationStore,
    RedisConversationStore,
)

TTL = 3600.0

BACKENDS = [
    pytest.param("memory", id="memory"),
    pytest.param("redis-fake", id="redis-fake"),
    pytest.param(
        "redis-live",
        id="redis-live",
        marks=pytest.mark.skipif(not os.environ.get("REDIS_URL"), reason="set REDIS_URL"),
    ),
]


class FakeClock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _store(backend: str, clock: FakeClock) -> ConversationStore:
    if backend == "memory":
        return MemoryConversationStore(ttl=TTL, clock=clock)
    if backend == "redis-live":
        # A unique namespace per test, so runs against a shared server never see each other's keys.
        client = redis.asyncio.from_url(os.environ["REDIS_URL"])
        return RedisConversationStore(client, namespace=f"live-{uuid4().hex}", ttl=TTL)
    return RedisConversationStore(fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer()), ttl=TTL)


def _run(scenario: Callable[[], Coroutine[Any, Any, Any]]) -> Any:
    return asyncio.run(scenario())


@pytest.mark.parametrize("backend", BACKENDS)
def test_a_remembered_fingerprint_is_claimed_once(backend: str) -> None:
    async def scenario() -> tuple[str | None, str | None]:
        store = _store(backend, FakeClock())
        await store.remember("fp-1", "conv-a")
        return await store.claim("fp-1"), await store.claim("fp-1")

    assert _run(scenario) == ("conv-a", None)


@pytest.mark.parametrize("backend", BACKENDS)
def test_an_unknown_fingerprint_claims_nothing(backend: str) -> None:
    async def scenario() -> str | None:
        return await _store(backend, FakeClock()).claim("never-stored")

    assert _run(scenario) is None


@pytest.mark.parametrize("backend", BACKENDS)
def test_parallel_claims_of_one_fingerprint_have_exactly_one_winner(backend: str) -> None:
    async def scenario() -> list[str | None]:
        store = _store(backend, FakeClock())
        await store.remember("fp-1", "conv-a")
        return list(await asyncio.gather(*(store.claim("fp-1") for _ in range(20))))

    results = _run(scenario)

    assert results.count("conv-a") == 1
    assert results.count(None) == 19


def test_memory_store_forgets_a_fingerprint_after_its_ttl() -> None:
    clock = FakeClock()

    async def scenario() -> str | None:
        store = MemoryConversationStore(ttl=TTL, clock=clock)
        await store.remember("fp-1", "conv-a")
        clock.now += TTL
        return await store.claim("fp-1")

    assert _run(scenario) is None


def test_redis_store_keeps_the_fingerprint_in_the_key_with_a_ttl() -> None:
    async def scenario() -> tuple[list[Any], int, Any]:
        client = fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer())
        store = RedisConversationStore(client, namespace="t", ttl=TTL)
        await store.remember("fp-1", "conv-a")
        keys = await client.keys("*")
        return keys, await client.pttl(keys[0]), await client.get(keys[0])

    keys, ttl_ms, value = _run(scenario)

    assert len(keys) == 1 and b"fp-1" in keys[0]
    assert 0 < ttl_ms <= TTL * 1000
    assert value == b"conv-a"
