"""Fingerprint -> conversation IDs, with a single claim per entry (ADR 0012).

`remember` adds a reply's fingerprint with its conversation ID. Two runs with the same history each
add their own entry, so each keeps its own ID. `claim` takes one entry and removes it in one atomic
step (a pop in memory, RPOP in Redis), so no two requests get the same entry.
"""

import time
from collections.abc import Callable
from typing import Protocol

import redis.asyncio


class ConversationStore(Protocol):
    async def remember(self, fingerprint: str, conversation_id: str) -> None: ...

    async def claim(self, fingerprint: str) -> str | None:
        """Return one conversation ID stored for this fingerprint, and remove that entry."""
        ...


class MemoryConversationStore:
    """The in-process store. Entries live for `ttl` seconds."""

    def __init__(self, *, ttl: float, clock: Callable[[], float] = time.time) -> None:
        self._ttl = ttl
        self._clock = clock
        self._entries: dict[str, list[tuple[str, float]]] = {}

    async def remember(self, fingerprint: str, conversation_id: str) -> None:
        now = self._clock()
        # ponytail: full sweep on every remember, O(entries). A heap by expiry if this shows up.
        for key in list(self._entries):
            live = [entry for entry in self._entries[key] if now < entry[1]]
            if live:
                self._entries[key] = live
            else:
                del self._entries[key]
        self._entries.setdefault(fingerprint, []).append((conversation_id, now + self._ttl))

    async def claim(self, fingerprint: str) -> str | None:
        now = self._clock()
        entries = self._entries.get(fingerprint, [])
        claimed: str | None = None
        while entries and claimed is None:
            conversation_id, expires_at = entries.pop()
            if now < expires_at:
                claimed = conversation_id
        if not entries:
            self._entries.pop(fingerprint, None)
        return claimed


class RedisConversationStore:
    """The Redis store, for more than one gateway instance. One list per fingerprint.

    `remember` pushes onto the list and refreshes its TTL, so the list lives until the newest entry
    has been idle for `ttl`; older entries can stay a little longer than their own TTL.
    `claim` is one RPOP, which removes the entry it returns.
    """

    def __init__(
        self, client: redis.asyncio.Redis, *, namespace: str = "agentgate", ttl: float
    ) -> None:
        self._client = client
        self._namespace = namespace
        self._ttl_ms = round(ttl * 1000)

    def _key(self, fingerprint: str) -> str:
        return f"{self._namespace}:conversation:{fingerprint}"

    async def remember(self, fingerprint: str, conversation_id: str) -> None:
        key = self._key(fingerprint)
        async with self._client.pipeline(transaction=True) as pipe:
            pipe.rpush(key, conversation_id)
            pipe.pexpire(key, self._ttl_ms)
            await pipe.execute()

    async def claim(self, fingerprint: str) -> str | None:
        raw = await self._client.rpop(self._key(fingerprint))
        return None if raw is None else raw.decode() if isinstance(raw, bytes) else str(raw)
