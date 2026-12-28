"""Retry and fallback before the first chunk (ADR 0006, issue #27).

The route calls `Attempts.run` for the upstream call. Nothing reaches the client until the
call returns, so a failure inside `run` can still become a JSON error. Once a stream has
sent its first content event, the route stops using this module.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Sequence

from agentgate.backends.base import Backend
from agentgate.core.errors import BackendError, BackendTimeout
from agentgate.core.types import Request

logger = logging.getLogger("agentgate.resilience")

# Tries per backend, the first try included. A backend that keeps failing is given up on, and
# the next backend in the list is tried.
MAX_ATTEMPTS = 3
# The longest wait before a retry that the gateway will take. A longer Retry-After ends retries
# on that backend, and the fallback is tried.
RETRY_BUDGET_SECONDS = 5.0
# The wait before a retry when the upstream sent no Retry-After.
RETRY_BACKOFF_SECONDS = 1.0


def is_retryable(error: BackendError) -> bool:
    """A failure that may pass: no HTTP status (dropped connection), 429, or a 5xx.

    A timeout never passes this test. A plain call that timed out was often generated in full
    upstream, so a retry would bill it again.
    """
    if isinstance(error, BackendTimeout):
        return False
    status = error.status_code
    return status is None or status == 429 or status >= 500


async def _pause(seconds: float) -> None:
    await asyncio.sleep(seconds)


class Attempts:
    """Runs one request against the backends in order, until one answers.

    Contract:
    - A retryable BackendError gets another try on the same backend, up to MAX_ATTEMPTS.
    - When a backend's tries run out, or its Retry-After is longer than RETRY_BUDGET_SECONDS,
      the next backend is tried. A fallback that cannot take the request's tools is skipped.
    - A BackendError that is not retryable is raised at once, with no fallback.
    - A fallback is tried only for a model it serves (`fallback_models`). For any other model
      the request fails with a 404 BackendError, and no upstream call is made.
    - When the fallback fails, the primary's last BackendError is raised. A fallback's error
      is logged, never sent, so a misconfigured fallback cannot hide the primary's failure.
    - `index` is the position of the backend that ran last. The ledger reads it.

    ponytail: one attempt count and one wait budget for every backend. Per-backend policy
    is a later change, with routing.
    """

    index: int = 0

    def __init__(self, backends: Sequence[Backend], fallback_models: Collection[str] = ()) -> None:
        self._backends = backends
        self._fallback_models = fallback_models

    async def run[T](self, request: Request, call: Callable[[Backend], Awaitable[T]]) -> T:
        primary_error: BackendError | None = None
        for index, backend in enumerate(self._backends):
            if index > 0 and request.tools and not backend.supports_tools:
                logger.warning("fallback %s skipped: it cannot take tools", backend.name)
                continue
            if index > 0 and request.model not in self._fallback_models:
                # Sending the name anyway would get a 404 from the fallback. Say so here instead.
                raise BackendError(
                    f"Model {request.model!r} is unavailable: fallback backend "
                    f"{backend.name!r} does not serve it.",
                    status_code=404,
                )
            self.index = index
            last: BackendError | None = None
            for attempt in range(1, MAX_ATTEMPTS + 1):
                try:
                    return await call(backend)
                except BackendError as exc:
                    if not is_retryable(exc):
                        if index == 0:
                            raise
                        logger.warning(
                            "fallback %s failed status=%s, the client gets the primary's error",
                            backend.name,
                            exc.status_code,
                        )
                        assert primary_error is not None  # the primary ran before the fallback
                        raise primary_error from None
                    last = exc
                    if attempt == MAX_ATTEMPTS:
                        break
                    wait = RETRY_BACKOFF_SECONDS if exc.retry_after is None else exc.retry_after
                    if wait > RETRY_BUDGET_SECONDS:
                        break
                    logger.warning(
                        "upstream %s failed status=%s, retry %d of %d in %.1f s",
                        backend.name,
                        exc.status_code,
                        attempt,
                        MAX_ATTEMPTS - 1,
                        wait,
                    )
                    await _pause(wait)
            if index == 0:
                primary_error = last
        assert primary_error is not None  # the primary's tries always end in an error
        raise primary_error
