"""Errors shared by the ingress layers and the backend adapters."""

from agentgate.core.types import Usage


class BackendError(Exception):
    """An upstream model call failed. `status_code` is None when there was no HTTP status.

    `retry_after` is the upstream's Retry-After in seconds, when it sent one as a number.
    `usage` is what the upstream reported before it failed, when the reply was billed but
    could not be used. The ledger adds it to the request's tokens.
    """

    status_code: int | None
    retry_after: float | None
    usage: Usage | None

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        retry_after: float | None = None,
        usage: Usage | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after
        self.usage = usage


class BackendTimeout(BackendError):
    """The upstream call timed out. Never retried or failed over, so the client gets it at once.

    A timeout has no status code. It is its own class, so retry code cannot treat it as a
    dropped connection by accident.
    """


def retry_after_seconds(value: str | None) -> float | None:
    """Parse a Retry-After header. Only the seconds form is read; a date or junk gives None.

    ponytail: the HTTP-date form is not read, so it falls back to the retry backoff. Add it
    when an upstream sends dates in practice.
    """
    if value is None or not value.strip().isascii() or not value.strip().isdigit():
        return None
    return float(value.strip())


class ModelUnavailable(Exception):
    """The request names a model this gateway does not serve. Raised before any upstream call."""

    def __init__(self, model: str) -> None:
        super().__init__(f"The model '{model}' is not available or does not exist.")
        self.model = model


class RequestRejected(Exception):
    """A request this gateway does not support. `field` is the name the client sent."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field
