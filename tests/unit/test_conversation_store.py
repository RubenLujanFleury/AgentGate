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
        return RedisConversationStore(client, namespace=f"live-{uuid4().hex}", ttl=TTL, clock=clock)
    return RedisConversationStore(
        fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer()), ttl=TTL, clock=clock
    )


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


@pytest.mark.parametrize("backend", BACKENDS)
def test_two_entries_for_one_fingerprint_are_claimed_one_each(backend: str) -> None:
    # Two runs with the same history each keep their own entry (ADR 0012, colliding histories).
    async def scenario() -> list[str | None]:
        store = _store(backend, FakeClock())
        await store.remember("fp-1", "conv-a")
        await store.remember("fp-1", "conv-b")
        return [await store.claim("fp-1") for _ in range(3)]

    claimed = _run(scenario)

    assert sorted(claimed[:2]) == ["conv-a", "conv-b"]
    assert claimed[2] is None


@pytest.mark.parametrize("backend", BACKENDS)
def test_parallel_claims_take_each_entry_once(backend: str) -> None:
    async def scenario() -> list[str | None]:
        store = _store(backend, FakeClock())
        for index in range(2):
            await store.remember("fp-1", f"conv-{index}")
        return list(await asyncio.gather(*(store.claim("fp-1") for _ in range(20))))

    results = _run(scenario)

    assert sorted(r for r in results if r is not None) == ["conv-0", "conv-1"]
    assert results.count(None) == 18


@pytest.mark.parametrize("backend", BACKENDS)
def test_an_expired_entry_is_not_claimable(backend: str) -> None:
    clock = FakeClock()

    async def scenario() -> str | None:
        store = _store(backend, clock)
        await store.remember("fp-1", "conv-a")
        clock.now += TTL
        return await store.claim("fp-1")

    assert _run(scenario) is None


def test_redis_store_keeps_only_live_entries_after_repeated_saves() -> None:
    # One reply every 10 minutes for 6 hours with a 1 hour TTL: only the last 6 are still live.
    async def scenario() -> int:
        clock = FakeClock()
        client = fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer())
        store = RedisConversationStore(client, namespace="t", ttl=TTL, clock=clock)
        for _ in range(36):
            await store.remember("fp-1", "conv")
            clock.now += 600
        return await client.zcard(store._key("fp-1"))

    assert _run(scenario) == 6


def test_memory_store_does_not_sweep_again_inside_the_interval() -> None:
    clock = FakeClock()
    store = MemoryConversationStore(ttl=10, clock=clock)

    async def scenario() -> None:
        await store.remember("fp-a", "conv-a")
        clock.now += 20  # fp-a has expired, but the sweep ran less than a minute ago
        await store.remember("fp-b", "conv-b")

    _run(scenario)

    assert "fp-a" in store._entries


def test_memory_store_never_claims_an_expired_entry_even_without_a_sweep() -> None:
    clock = FakeClock()
    store = MemoryConversationStore(ttl=10, clock=clock)

    async def scenario() -> str | None:
        await store.remember("fp-a", "conv-a")
        clock.now += 20
        return await store.claim("fp-a")

    assert _run(scenario) is None


def test_memory_store_drops_expired_entries_when_it_remembers_another() -> None:
    clock = FakeClock()
    store = MemoryConversationStore(ttl=TTL, clock=clock)

    async def scenario() -> None:
        await store.remember("fp-old", "conv-old")
        clock.now += TTL
        await store.remember("fp-new", "conv-new")

    _run(scenario)

    assert "fp-old" not in store._entries


def test_memory_store_forgets_a_fingerprint_after_its_ttl() -> None:
    clock = FakeClock()

    async def scenario() -> str | None:
        store = MemoryConversationStore(ttl=TTL, clock=clock)
        await store.remember("fp-1", "conv-a")
        clock.now += TTL
        return await store.claim("fp-1")

    assert _run(scenario) is None


def test_redis_store_keeps_the_fingerprint_in_the_key_with_a_ttl() -> None:
    async def scenario() -> tuple[list[Any], int, list[Any]]:
        client = fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer())
        store = RedisConversationStore(client, namespace="t", ttl=TTL)
        await store.remember("fp-1", "conv-a")
        keys = await client.keys("*")
        return keys, await client.pttl(keys[0]), await client.zrange(keys[0], 0, -1)

    keys, ttl_ms, members = _run(scenario)

    assert len(keys) == 1 and b"fp-1" in keys[0]
    assert 0 < ttl_ms <= TTL * 1000
    assert [member.split(b"|", 1)[1] for member in members] == [b"conv-a"]
