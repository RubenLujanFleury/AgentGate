"""Gateway API key check: `Authorization: Bearer <key>`, compared in constant time."""

import hmac
from collections.abc import Callable
from typing import Annotated

from fastapi import Header


class Unauthorized(Exception):
    """The request has no key, or the wrong one. Mapped to a 401 in the OpenAI envelope."""


def bearer_auth(expected: str) -> Callable[..., None]:
    """Build a FastAPI dependency that accepts only the expected bearer token."""
    expected_bytes = expected.encode()

    def check(authorization: Annotated[str | None, Header()] = None) -> None:
        scheme, _, token = (authorization or "").partition(" ")
        if scheme != "Bearer" or not hmac.compare_digest(token.encode(), expected_bytes):
            raise Unauthorized()

    return check
