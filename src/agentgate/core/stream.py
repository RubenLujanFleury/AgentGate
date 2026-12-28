"""Internal stream events. Every backend's `stream` produces these.

Imports only pydantic and the standard library.
"""

from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from agentgate.core.types import FinishReason, Usage


class TextDelta(BaseModel):
    type: Literal["text_delta"] = "text_delta"
    text: str


class ToolCallStart(BaseModel):
    """`index` counts tool calls from 0. It is not the provider's content block index."""

    type: Literal["tool_call_start"] = "tool_call_start"
    index: int = Field(..., ge=0)
    id: str
    name: str


class ToolCallArgumentsDelta(BaseModel):
    """A fragment of JSON text. One index's fragments join, in order, into one JSON object."""

    type: Literal["tool_call_arguments_delta"] = "tool_call_arguments_delta"
    index: int = Field(..., ge=0)
    arguments: str


class UsageEvent(BaseModel):
    """Token totals for the whole request, not a delta."""

    type: Literal["usage"] = "usage"
    usage: Usage


class FinishEvent(BaseModel):
    """A clean end. `finish_reason` is None when the provider's reason has no core equivalent."""

    type: Literal["finish"] = "finish"
    finish_reason: FinishReason | None


class ErrorEvent(BaseModel):
    """The stream failed after it opened. `message` is safe to show to a client.

    `timeout` is True when the failure was an upstream timeout, so the route can classify it
    before any content was sent.
    """

    type: Literal["error"] = "error"
    message: str
    timeout: bool = False


StreamEvent = Annotated[
    TextDelta | ToolCallStart | ToolCallArgumentsDelta | UsageEvent | FinishEvent | ErrorEvent,
    Field(discriminator="type"),
]


async def end_with_terminal(
    events: AsyncGenerator[StreamEvent, None],
) -> AsyncGenerator[StreamEvent, None]:
    """Pass events through so that exactly one FinishEvent or ErrorEvent comes out, last.

    A finish is held until the source ends, because some providers send usage after it.
    A source that ends without a finish gets an ErrorEvent. Closing this closes the source.
    """
    finish: FinishEvent | None = None
    async with aclosing(events):
        async for event in events:
            if isinstance(event, FinishEvent):
                finish = event
                continue
            yield event
            if isinstance(event, ErrorEvent):
                return
    yield finish or ErrorEvent(message="Upstream stream ended before it finished")
