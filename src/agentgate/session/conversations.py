"""Fingerprint -> conversation ID, with a single claim (ADR 0012).

`remember` stores a reply's fingerprint with its conversation ID. `claim` returns the ID and
deletes the entry in one atomic step (GETDEL in Redis, a pop in memory), so two requests that
present the same history never share an ID.
"""

import time
from collections.abc import Callable
from typing import Protocol

import redis.asyncio


class ConversationStore(Protocol):
    async def remember(self, fingerprint: str, conversation_id: str) -> None: ...

    async def claim(self, fingerprint: str) -> str | None:
        """Return the conversation ID stored for this fingerprint, and remove the entry."""
        ...


class MemoryConversationStore:
    """The in-process store. Entries live for `ttl` seconds."""

    def __init__(self, *, ttl: float, clock: Callable[[], float] = time.time) -> None:
        self._ttl = ttl
        self._clock = clock
        self._entries: dict[str, tuple[str, float]] = {}

    async def remember(self, fingerprint: str, conversation_id: str) -> None:
        self._entries[fingerprint] = (conversation_id, self._clock() + self._ttl)

    async def claim(self, fingerprint: str) -> str | None:
        entry = self._entries.pop(fingerprint, None)
        if entry is None or self._clock() >= entry[1]:
            return None
        return entry[0]


class RedisConversationStore:
    """The Redis store, for more than one gateway instance. One key per fingerprint."""

    def __init__(
        self, client: redis.asyncio.Redis, *, namespace: str = "agentgate", ttl: float
    ) -> None:
        self._client = client
        self._namespace = namespace
        self._ttl_ms = round(ttl * 1000)

    def _key(self, fingerprint: str) -> str:
        return f"{self._namespace}:conversation:{fingerprint}"

    async def remember(self, fingerprint: str, conversation_id: str) -> None:
        await self._client.set(self._key(fingerprint), conversation_id, px=self._ttl_ms)

    async def claim(self, fingerprint: str) -> str | None:
        raw = await self._client.getdel(self._key(fingerprint))
        return None if raw is None else raw.decode() if isinstance(raw, bytes) else str(raw)
