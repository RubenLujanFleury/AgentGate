"""Scripted fake backend. The only backend unit tests may use.

Per gateway-plan.md section 6B (seams to test with fakes). It satisfies the
Backend protocol in backends/base.py structurally.
"""

import asyncio
from collections.abc import AsyncGenerator

from agentgate.core.errors import BackendError
from agentgate.core.stream import StreamEvent, end_with_terminal
from agentgate.core.types import Request, Response


class FakeBackend:
    """Returns pre-scripted Responses and streams, one per call, in the order given.

    Contract:
    - Constructed with a script of Response objects, a list of scripted streams, or both.
    - Each complete() call returns the next scripted response.
    - Each stream() call replays the next scripted stream. A scripted stream may be
      empty or have no finish event, to test what the caller sees then.
    - A BackendError in the script or in the streams is raised in place of a reply, so a
      test can script a failure for one attempt. A stream entry that is a BackendError fails
      on its first read, as an adapter does when upstream refuses the request.
    - `name` and `supports_tools` come from the constructor, so a test can build a fallback
      that cannot take tools.
    - Each event waits one loop turn, as a network read would, so a consumer can cancel
      mid-stream. `cut_short` counts streams closed before their script ran out, which is
      how a test sees that the upstream call was cancelled.
    - The request is not used to choose the response. ASSUMED: request is
      accepted and ignored, because the fake only replays the script.
    - Makes no network calls.

    Failure modes:
    - No responses and no streams at construction: ValueError. ASSUMED: fail at setup, so a
      test with no script never reaches complete().
    - complete() or stream() after its script is used up: RuntimeError. ASSUMED: this is a
      test-setup bug, not an upstream failure, so it is not BackendError.

    Learn: typing.Protocol (structural typing); test doubles.
    """

    name = "fake"

    def __init__(
        self,
        script: list[Response | BackendError] | None = None,
        streams: list[list[StreamEvent] | BackendError] | None = None,
        *,
        name: str = "fake",
        supports_tools: bool = True,
    ) -> None:
        if not script and not streams:
            raise ValueError("Did not receive a response")
        self.script = script or []
        self.streams = streams or []
        self.name = name
        self.supports_tools = supports_tools
        self.cut_short = 0

    async def complete(self, request: Request) -> Response:
        if not self.script:
            raise RuntimeError("Unable to complete request")
        item = self.script.pop(0)
        if isinstance(item, BackendError):
            raise item
        return item

    def stream(self, request: Request) -> AsyncGenerator[StreamEvent, None]:
        if not self.streams:
            raise RuntimeError("Unable to stream request")
        item = self.streams.pop(0)
        if isinstance(item, BackendError):
            return self._refuse(item)
        return end_with_terminal(self._replay(item))

    async def _refuse(self, error: BackendError) -> AsyncGenerator[StreamEvent, None]:
        # Like an adapter whose upstream answers with an error: it fails on the first read.
        raise error
        yield  # makes this an async generator

    async def _replay(self, events: list[StreamEvent]) -> AsyncGenerator[StreamEvent, None]:
        remaining = list(events)
        try:
            while remaining:
                await asyncio.sleep(0)
                yield remaining.pop(0)
        finally:
            if remaining:
                self.cut_short += 1
