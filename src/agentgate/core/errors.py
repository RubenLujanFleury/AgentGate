"""Errors shared by the ingress layers and the backend adapters."""


class BackendError(Exception):
    """An upstream model call failed. `status_code` is None when there was no HTTP status."""

    status_code: int | None

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class RequestRejected(Exception):
    """A request this gateway does not support. `field` is the name the client sent."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field
