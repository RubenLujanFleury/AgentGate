"""Normalized error raised by every backend adapter."""


class BackendError(Exception):
    """An upstream model call failed. `status_code` is None when there was no HTTP status."""

    status_code: int | None

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
