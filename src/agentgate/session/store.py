"""Session state: pending tool calls, shared across gateway instances (ADR 0010).

A pending call is written when a tool call is made and closed by a tool result, or by the
sweep once its deadline has passed. Both implementations follow the same rules:
- A call lives for `pending_ttl` seconds from when it was added (its deadline), then for
  `grace` more, so the sweep can still read it after the deadline.
- `sweep_expired` returns each call past its deadline once, and only if its value is still
  readable. A call that outlived its grace period is lost and produces nothing.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

# ponytail: grace is a fixed 60 s. Make it a setting if the sweep ever runs less often than that.
PENDING_CALL_GRACE_SECONDS = 60.0


@dataclass(frozen=True)
class ExpiredCall:
    conversation_id: str
    tool_call_id: str
    value: str


class SessionStore(Protocol):
    async def add_pending(self, conversation_id: str, tool_call_id: str, value: str) -> None: ...

    async def get_pending(self, conversation_id: str, tool_call_id: str) -> str | None: ...

    async def resolve_pending(self, conversation_id: str, tool_call_id: str) -> str | None:
        """A tool result arrived: return the pending value and remove the call from the sweep."""
        ...

    async def sweep_expired(self) -> list[ExpiredCall]: ...


Clock = Callable[[], float]
DEFAULT_PENDING_TTL = 3600.0
