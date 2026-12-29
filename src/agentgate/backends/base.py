"""The Backend protocol: the one interface every model provider adapter implements.

Per gateway-plan.md section 6B, backends may import httpx, provider SDKs, and this
protocol. They must not import api, gateway, or routing.
"""

from collections.abc import AsyncGenerator
from typing import Protocol

from agentgate.core.stream import StreamEvent
from agentgate.core.types import Request, Response


class Backend(Protocol):
    """A model provider that can answer a chat request, whole or as a stream.

    Contract:
    - `name` is the backend's label, written to the ledger. Each adapter sets it.
    - `complete` takes a core Request and returns a core Response, whatever
      format the upstream provider uses.
    - `complete` does not retry, time out, or fall back. Those belong to
      resilience/ and routing/ (Weeks 4 and 9).
    - ASSUMED: `complete` is a coroutine, because the gateway runs on asyncio
      and Week 3 cancels upstream work by cancelling the task.

    - `stream` yields core StreamEvents and ends with exactly one FinishEvent or
      ErrorEvent, always last. At most one UsageEvent comes before it. Adapters get
      this by wrapping their events in `end_with_terminal` (core/stream.py).
    - Closing the stream (`aclose()`) closes the upstream call.

    Failure modes: `complete` failures, and `stream` failures before upstream accepts
    the request, are raised as BackendError
    (core/errors.py). No raw provider exception or response
    body escapes the adapter. Once a stream is open, a failure is an ErrorEvent.

    Tests: none. A protocol has no behavior to fail red. Its contract is tested
    through backends/fake.py and the adapter tests.

    Learn: typing.Protocol (structural typing); async def and asyncio tasks.
    """

    name: str
    # False when the adapter cannot take tool definitions. A fallback that is False is skipped
    # for a request that has tools (resilience/retry.py).
    supports_tools: bool

    async def complete(self, request: Request) -> Response:
        raise NotImplementedError

    def stream(self, request: Request) -> AsyncGenerator[StreamEvent, None]:
        raise NotImplementedError
