"""Contract tests for the session store (issue #56, ADR 0010).

One set of tests runs against both implementations:
- memory: the in-process store.
- redis-fake: RedisSessionStore over fakeredis, so make check needs no Redis server.
- redis-live: RedisSessionStore over REDIS_URL. Skipped unless REDIS_URL is set.

Run: uv run pytest tests/unit/test_session_store.py -q
"""

import asyncio
import os
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

import fakeredis
import pytest
import redis.asyncio

from agentgate.session.memory_store import MemorySessionStore
from agentgate.session.redis_store import RedisSessionStore
from agentgate.session.store import ExpiredCall, SessionStore

PENDING_TTL = 3600.0
GRACE = 60.0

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


@asynccontextmanager
async def open_store(
    backend: str,
    *,
    clock: Callable[[], float],
    pending_ttl: float = PENDING_TTL,
    grace: float = GRACE,
) -> AsyncIterator[SessionStore]:
    if backend == "memory":
        yield MemorySessionStore(pending_ttl=pending_ttl, grace=grace, clock=clock)
        return
    client: redis.asyncio.Redis
    if backend == "redis-fake":
        client = fakeredis.FakeAsyncRedis()
    else:
        client = redis.asyncio.from_url(os.environ["REDIS_URL"])
    try:
        # A fresh namespace per test keeps live Redis runs from seeing each other's keys.
        yield RedisSessionStore(
            client,
            namespace=f"test-{uuid4().hex}",
            pending_ttl=pending_ttl,
            grace=grace,
            clock=clock,
        )
    finally:
        await client.aclose()


@pytest.mark.parametrize("backend", BACKENDS)
def test_unknown_call_reads_as_none(backend: str) -> None:
    async def scenario() -> None:
        async with open_store(backend, clock=FakeClock()) as store:
            assert await store.get_pending("conv-1", "call-1") is None

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)


@pytest.mark.parametrize("backend", BACKENDS)
def test_stores_and_reads_a_pending_call(backend: str) -> None:
    async def scenario() -> None:
        async with open_store(backend, clock=FakeClock()) as store:
            await store.add_pending("conv-1", "call-1", '{"name":"search"}')

            assert await store.get_pending("conv-1", "call-1") == '{"name":"search"}'

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)


@pytest.mark.parametrize("backend", BACKENDS)
def test_same_tool_call_id_in_two_conversations_stays_apart(backend: str) -> None:
    async def scenario() -> None:
        async with open_store(backend, clock=FakeClock()) as store:
            await store.add_pending("conv-1", "call-1", "first")
            await store.add_pending("conv-2", "call-1", "second")

            assert await store.get_pending("conv-1", "call-1") == "first"
            assert await store.get_pending("conv-2", "call-1") == "second"

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)


@pytest.mark.parametrize("backend", BACKENDS)
def test_resolve_returns_the_call_and_removes_it_from_the_sweep(backend: str) -> None:
    async def scenario() -> None:
        clock = FakeClock()
        async with open_store(backend, clock=clock) as store:
            await store.add_pending("conv-1", "call-1", "payload")

            assert await store.resolve_pending("conv-1", "call-1") == "payload"
            assert await store.get_pending("conv-1", "call-1") is None
            assert await store.resolve_pending("conv-1", "call-1") is None

            clock.now += PENDING_TTL + 1
            assert await store.sweep_expired() == []

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)


@pytest.mark.parametrize("backend", BACKENDS)
def test_sweep_ignores_a_call_before_its_deadline(backend: str) -> None:
    async def scenario() -> None:
        clock = FakeClock()
        async with open_store(backend, clock=clock) as store:
            await store.add_pending("conv-1", "call-1", "payload")

            clock.now += PENDING_TTL - 1
            assert await store.sweep_expired() == []
            assert await store.get_pending("conv-1", "call-1") == "payload"

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)


@pytest.mark.parametrize("backend", BACKENDS)
def test_sweep_closes_a_call_past_its_deadline_once(backend: str) -> None:
    async def scenario() -> None:
        clock = FakeClock()
        async with open_store(backend, clock=clock) as store:
            await store.add_pending("conv-1", "call-1", "payload")

            clock.now += PENDING_TTL + 1
            assert await store.sweep_expired() == [
                ExpiredCall(conversation_id="conv-1", tool_call_id="call-1", value="payload")
            ]
            assert await store.sweep_expired() == []
            assert await store.get_pending("conv-1", "call-1") is None

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)


@pytest.mark.parametrize("backend", BACKENDS)
def test_two_sweeps_at_once_close_a_call_once(backend: str) -> None:
    async def scenario() -> None:
        clock = FakeClock()
        async with open_store(backend, clock=clock) as store:
            await store.add_pending("conv-1", "call-1", "payload")
            clock.now += PENDING_TTL + 1

            first, second = await asyncio.gather(store.sweep_expired(), store.sweep_expired())

            assert len(first) + len(second) == 1

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)


@pytest.mark.parametrize("backend", BACKENDS)
def test_call_past_its_grace_period_is_lost_and_not_closed(backend: str) -> None:
    # Real time: the key has to really expire. Deadline 0.1 s, grace 0.1 s.
    async def scenario() -> None:
        async with open_store(backend, clock=time.time, pending_ttl=0.1, grace=0.1) as store:
            await store.add_pending("conv-1", "call-1", "payload")

            await asyncio.sleep(0.6)

            assert await store.get_pending("conv-1", "call-1") is None
            assert await store.sweep_expired() == []

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)


def test_redis_pending_call_is_readable_by_another_instance() -> None:
    async def scenario() -> None:
        server = fakeredis.FakeServer()
        clock = FakeClock()
        writer = fakeredis.FakeAsyncRedis(server=server)
        reader = fakeredis.FakeAsyncRedis(server=server)
        try:
            first = RedisSessionStore(writer, namespace="shared", clock=clock)
            second = RedisSessionStore(reader, namespace="shared", clock=clock)
            await first.add_pending("conv-1", "call-1", "payload")

            assert await second.get_pending("conv-1", "call-1") == "payload"
        finally:
            await writer.aclose()
            await reader.aclose()

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)


class _RacingClient:
    """Proxies a Redis client; runs `before_removal` once, just before the sweep removes a call."""

    def __init__(self, client: redis.asyncio.Redis, before_removal: Callable[[], Any]) -> None:
        self._client = client
        self._before_removal = before_removal
        self.armed = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    async def _fire(self) -> None:
        if self.armed:
            self.armed = False
            await self._before_removal()

    async def delete(self, *names: str) -> Any:
        await self._fire()
        return await self._client.delete(*names)

    def pipeline(self, transaction: bool = True) -> "_RacingPipeline":
        return _RacingPipeline(self, self._client.pipeline(transaction=transaction))


class _RacingPipeline:
    def __init__(self, owner: _RacingClient, inner: Any) -> None:
        self._owner = owner
        self._inner = inner

    async def __aenter__(self) -> "_RacingPipeline":
        await self._inner.__aenter__()
        return self

    async def __aexit__(self, *exc: object) -> Any:
        return await self._inner.__aexit__(*exc)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def execute(self) -> Any:
        await self._owner._fire()
        return await self._inner.execute()


def test_resolve_racing_a_sweep_is_answered_by_exactly_one_side() -> None:
    # Resolve lands in the middle of the sweep. Either it wins and the sweep returns nothing,
    # or the sweep wins and resolve returns nothing. Both returning the payload is the bug.
    async def scenario() -> None:
        server = fakeredis.FakeServer()
        clock = FakeClock()
        resolver = RedisSessionStore(
            fakeredis.FakeAsyncRedis(server=server), namespace="race", clock=clock
        )
        resolved: list[str | None] = []

        async def resolve_now() -> None:
            resolved.append(await resolver.resolve_pending("conv-1", "call-1"))

        racing = _RacingClient(fakeredis.FakeAsyncRedis(server=server), before_removal=resolve_now)
        sweeper = RedisSessionStore(racing, namespace="race", clock=clock)  # type: ignore[arg-type]
        try:
            await sweeper.add_pending("conv-1", "call-1", "payload")
            clock.now += PENDING_TTL + 1
            racing.armed = True

            swept = await sweeper.sweep_expired()
            resolve_result = resolved[0] if resolved else None

            assert (swept == []) != (resolve_result is None), (swept, resolve_result)
        finally:
            await racing._client.aclose()
            await resolver._client.aclose()

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)


@pytest.mark.parametrize("backend", BACKENDS)
def test_key_outlives_its_deadline_by_the_grace_period(backend: str) -> None:
    # ADR 0010: the key lives for pending_ttl plus grace, so the sweep can still read it.
    async def scenario() -> None:
        clock = FakeClock()
        async with open_store(backend, clock=clock) as store:
            await store.add_pending("conv-1", "call-1", "payload")

            clock.now += PENDING_TTL + GRACE - 1
            assert await store.get_pending("conv-1", "call-1") == "payload"

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)


def test_redis_key_ttl_includes_the_grace_period() -> None:
    async def scenario() -> None:
        client = fakeredis.FakeAsyncRedis()
        try:
            store = RedisSessionStore(client, namespace="ttl", pending_ttl=PENDING_TTL, grace=GRACE)
            await store.add_pending("conv-1", "call-1", "payload")

            (key,) = await client.keys("ttl:pending:*")
            pttl_ms = await client.pttl(key)

            # PTTL counts down in real time, so allow a few seconds of slack below the total.
            assert (PENDING_TTL + GRACE - 5) * 1000 < pttl_ms <= (PENDING_TTL + GRACE) * 1000
        finally:
            await client.aclose()

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)
