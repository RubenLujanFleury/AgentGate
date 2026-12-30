"""Gateway API key check: `Authorization: Bearer <key>`, compared in constant time."""

import hmac
from collections.abc import Callable
from typing import Annotated

from fastapi import Header
from fastapi import Request as HttpRequest

from agentgate.observability.recorder import NoopRecorder, Recorder


class Unauthorized(Exception):
    """The request has no key, or the wrong one. Mapped to a 401 in the OpenAI envelope."""


def bearer_auth(expected: str, recorder: Recorder | None = None) -> Callable[..., None]:
    """Build a FastAPI dependency that accepts only the expected bearer token.

    Each check is one "auth" span, with `auth.result` set to "ok" or "rejected".
    """
    expected_bytes = expected.encode()
    recorder = recorder if recorder is not None else NoopRecorder()

    def check(
        http_request: HttpRequest,
        authorization: Annotated[str | None, Header()] = None,
    ) -> None:
        with recorder.span("auth", {"request.id": http_request.state.request_id}) as span:
            scheme, _, token = (authorization or "").partition(" ")
            accepted = scheme == "Bearer" and hmac.compare_digest(token.encode(), expected_bytes)
            span.set_attribute("auth.result", "ok" if accepted else "rejected")
        if not accepted:
            raise Unauthorized()

    return check
