"""Fingerprint -> conversation IDs, with a single claim per entry (ADR 0012).

`remember` adds a reply's fingerprint with its conversation ID. Two runs with the same history each
add their own entry, so each keeps its own ID. `claim` takes one entry and removes it in one atomic
step (a pop in memory, ZPOPMIN in Redis), so no two requests get the same entry.
"""

import time
from collections.abc import Callable
from typing import Protocol
from uuid import uuid4

import redis.asyncio

# How often the memory store sweeps expired entries. Expired entries are never claimable, so the
# sweep only bounds memory.
SWEEP_INTERVAL = 60.0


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
        self._last_sweep = float("-inf")

    async def remember(self, fingerprint: str, conversation_id: str) -> None:
        now = self._clock()
        if now - self._last_sweep >= SWEEP_INTERVAL:
            self._sweep(now)
        self._entries.setdefault(fingerprint, []).append((conversation_id, now + self._ttl))

    def _sweep(self, now: float) -> None:
        # ponytail: O(entries) sweep, once per SWEEP_INTERVAL. Heap by expiry if it shows up.
        self._last_sweep = now
        for key in list(self._entries):
            live = [entry for entry in self._entries[key] if now < entry[1]]
            if live:
                self._entries[key] = live
            else:
                del self._entries[key]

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
    """The Redis store, for more than one gateway instance. One sorted set per fingerprint.

    Each entry is a member scored by its expiry time, so it is claimable only until then. `remember`
    and `claim` drop expired members first, in the same transaction, so the set never holds more
    than its live entries. `claim` pops the live member with the lowest score (ZPOPMIN).
    Expiry uses the gateway clock, so instances must agree on time.
    """

    def __init__(
        self,
        client: redis.asyncio.Redis,
        *,
        namespace: str = "agentgate",
        ttl: float,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._client = client
        self._namespace = namespace
        self._ttl = ttl
        self._ttl_ms = round(ttl * 1000)
        self._clock = clock

    def _key(self, fingerprint: str) -> str:
        return f"{self._namespace}:conversation:{fingerprint}"

    async def remember(self, fingerprint: str, conversation_id: str) -> None:
        key = self._key(fingerprint)
        now = self._clock()
        # The uuid keeps two entries with the same ID distinct; the ID follows the first "|".
        member = f"{uuid4().hex}|{conversation_id}"
        async with self._client.pipeline(transaction=True) as pipe:
            pipe.zremrangebyscore(key, "-inf", now)
            pipe.zadd(key, {member: now + self._ttl})
            pipe.pexpire(key, self._ttl_ms)
            await pipe.execute()

    async def claim(self, fingerprint: str) -> str | None:
        key = self._key(fingerprint)
        async with self._client.pipeline(transaction=True) as pipe:
            pipe.zremrangebyscore(key, "-inf", self._clock())
            pipe.zpopmin(key, 1)
            _, popped = await pipe.execute()
        if not popped:
            return None
        raw = popped[0][0]
        member = raw.decode() if isinstance(raw, bytes) else str(raw)
        return member.split("|", 1)[1]
