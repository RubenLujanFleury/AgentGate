"""The Redis session store, for more than one gateway instance (ADR 0010).

Each pending call is one key with a TTL of pending_ttl + grace. Its member in the sorted set
`<namespace>:pending-deadlines` is scored by its deadline. The sweep claims a call with ZREM,
and closes it only if ZREM removed the member.
"""

import json
import time
from collections.abc import Callable
from typing import Any

import redis.asyncio

from agentgate.session.store import (
    DEFAULT_PENDING_TTL,
    PENDING_CALL_GRACE_SECONDS,
    ExpiredCall,
)


def _text(raw: Any) -> str:
    # redis-py returns bytes, or str when the client has decode_responses=True.
    return raw.decode() if isinstance(raw, bytes) else str(raw)


def _member(conversation_id: str, tool_call_id: str) -> str:
    # JSON keeps IDs that contain ":" from colliding.
    return json.dumps([conversation_id, tool_call_id])


class RedisSessionStore:
    def __init__(
        self,
        client: redis.asyncio.Redis,
        *,
        namespace: str = "agentgate",
        pending_ttl: float = DEFAULT_PENDING_TTL,
        grace: float = PENDING_CALL_GRACE_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._client = client
        self._namespace = namespace
        self._deadlines_key = f"{namespace}:pending-deadlines"
        self._pending_ttl = pending_ttl
        self._grace = grace
        self._clock = clock

    def _key(self, conversation_id: str, tool_call_id: str) -> str:
        return f"{self._namespace}:pending:{_member(conversation_id, tool_call_id)}"

    async def add_pending(self, conversation_id: str, tool_call_id: str, value: str) -> None:
        now = self._clock()
        ttl_ms = round((self._pending_ttl + self._grace) * 1000)
        async with self._client.pipeline(transaction=True) as pipe:
            pipe.set(self._key(conversation_id, tool_call_id), value, px=ttl_ms)
            pipe.zadd(
                self._deadlines_key,
                {_member(conversation_id, tool_call_id): now + self._pending_ttl},
            )
            await pipe.execute()

    async def get_pending(self, conversation_id: str, tool_call_id: str) -> str | None:
        raw = await self._client.get(self._key(conversation_id, tool_call_id))
        return None if raw is None else _text(raw)

    async def resolve_pending(self, conversation_id: str, tool_call_id: str) -> str | None:
        key = self._key(conversation_id, tool_call_id)
        async with self._client.pipeline(transaction=True) as pipe:
            pipe.get(key)
            pipe.delete(key)
            pipe.zrem(self._deadlines_key, _member(conversation_id, tool_call_id))
            raw, _, _ = await pipe.execute()
        return None if raw is None else _text(raw)

    async def sweep_expired(self) -> list[ExpiredCall]:
        now = self._clock()
        members = await self._client.zrangebyscore(self._deadlines_key, "-inf", now)
        closed: list[ExpiredCall] = []
        for raw_member in members:
            member = _text(raw_member)
            conversation_id, tool_call_id = json.loads(member)
            key = self._key(conversation_id, tool_call_id)
            # One transaction: a resolve either runs entirely before it (and the sweep sees
            # nothing) or entirely after it (and resolve sees nothing).
            async with self._client.pipeline(transaction=True) as pipe:
                pipe.zrem(self._deadlines_key, member)
                pipe.get(key)
                pipe.delete(key)
                removed, value, _ = await pipe.execute()
            # Only the sweep whose ZREM removes the member closes the call.
            if removed and value is not None:
                closed.append(ExpiredCall(conversation_id, tool_call_id, _text(value)))
        return closed
