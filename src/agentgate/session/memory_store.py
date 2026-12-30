"""The in-process session store. The default for a single gateway instance (ADR 0010)."""

import time

from agentgate.session.store import (
    DEFAULT_PENDING_TTL,
    PENDING_CALL_GRACE_SECONDS,
    Clock,
    ExpiredCall,
)


class MemorySessionStore:
    def __init__(
        self,
        *,
        pending_ttl: float = DEFAULT_PENDING_TTL,
        grace: float = PENDING_CALL_GRACE_SECONDS,
        clock: Clock = time.time,
    ) -> None:
        self._pending_ttl = pending_ttl
        self._grace = grace
        self._clock = clock
        # (conversation_id, tool_call_id) -> (value, time the value stops being readable)
        self._calls: dict[tuple[str, str], tuple[str, float]] = {}
        # Stands in for the Redis sorted set: key -> deadline.
        self._deadlines: dict[tuple[str, str], float] = {}

    async def add_pending(self, conversation_id: str, tool_call_id: str, value: str) -> None:
        now = self._clock()
        key = (conversation_id, tool_call_id)
        self._calls[key] = (value, now + self._pending_ttl + self._grace)
        self._deadlines[key] = now + self._pending_ttl

    async def get_pending(self, conversation_id: str, tool_call_id: str) -> str | None:
        entry = self._calls.get((conversation_id, tool_call_id))
        if entry is None or self._clock() >= entry[1]:
            return None
        return entry[0]

    async def resolve_pending(self, conversation_id: str, tool_call_id: str) -> str | None:
        key = (conversation_id, tool_call_id)
        self._deadlines.pop(key, None)
        entry = self._calls.pop(key, None)
        if entry is None or self._clock() >= entry[1]:
            return None
        return entry[0]

    async def sweep_expired(self) -> list[ExpiredCall]:
        now = self._clock()
        closed: list[ExpiredCall] = []
        for key in [key for key, deadline in self._deadlines.items() if deadline <= now]:
            # Claiming the entry is the ZREM: only the first sweep to pop it closes the call.
            if self._deadlines.pop(key, None) is None:
                continue
            entry = self._calls.pop(key, None)
            if entry is not None and now < entry[1]:
                closed.append(ExpiredCall(key[0], key[1], entry[0]))
        return closed
