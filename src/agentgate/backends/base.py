"""The Backend protocol: the one interface every model provider adapter implements.

Per gateway-plan.md section 6B, backends may import httpx, provider SDKs, and this
protocol. They must not import api, gateway, or routing.
"""

from typing import Protocol

from agentgate.core.types import Request, Response


class Backend(Protocol):
    """A model provider that can complete a non-streaming chat request.

    Contract:
    - `name` is the backend's label, written to the ledger. Each adapter sets it.
    - `complete` takes a core Request and returns a core Response, whatever
      format the upstream provider uses.
    - `complete` does not retry, time out, or fall back. Those belong to
      resilience/ and routing/ (Weeks 4 and 9).
    - ASSUMED: `complete` is a coroutine, because the gateway runs on asyncio
      and Week 3 cancels upstream work by cancelling the task.

    Failure modes: upstream failures are raised as BackendError
    (core/errors.py). No raw provider exception or response
    body escapes the adapter.

    Tests: none. A protocol has no behavior to fail red. Its contract is tested
    through backends/fake.py and the adapter tests.

    Learn: typing.Protocol (structural typing); async def and asyncio tasks.
    """

    name: str

    async def complete(self, request: Request) -> Response:
        raise NotImplementedError
