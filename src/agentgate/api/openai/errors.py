"""OpenAI error envelope: {"error": {"message", "type", "code"}}.

Installed on the app so every failure the OpenAI routes can hit comes back in this shape.
"""

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from agentgate.api.openai.auth import Unauthorized
from agentgate.core.errors import BackendError, BackendTimeout, ModelUnavailable, RequestRejected

BACKEND_TIMEOUT_MESSAGE = "The backend timed out."


def error_body(message: str, error_type: str, code: str | None) -> dict[str, object]:
    return {"error": {"message": message, "type": error_type, "code": code}}


def _envelope(status: int, message: str, error_type: str, code: str | None) -> JSONResponse:
    return JSONResponse(error_body(message, error_type, code), status_code=status)


def backend_status(exc: BackendError) -> int:
    """Pass a real 4xx/5xx from upstream through (e.g. 429 so SDKs back off); a timeout is 504;
    anything else is 502."""
    if isinstance(exc, BackendTimeout):
        return 504
    return exc.status_code if exc.status_code and exc.status_code >= 400 else 502


def install_openai_error_handlers(app: FastAPI) -> None:
    """Map the gateway's failures to OpenAI-shaped error responses."""

    @app.exception_handler(RequestRejected)
    async def _rejected(request: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, RequestRejected)
        return _envelope(
            400,
            f"Unsupported parameter '{exc.field}': {exc}",
            "invalid_request_error",
            "unsupported_parameter",
        )

    @app.exception_handler(RequestValidationError)
    async def _invalid(request: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, RequestValidationError)
        first = exc.errors()[0]
        # loc is ("body", "field", ...); drop the leading "body".
        field = ".".join(str(part) for part in first["loc"][1:])
        return _envelope(400, f"{field}: {first['msg']}", "invalid_request_error", None)

    @app.exception_handler(ModelUnavailable)
    async def _model_unavailable(request: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, ModelUnavailable)
        return _envelope(404, str(exc), "invalid_request_error", "model_not_found")

    @app.exception_handler(Unauthorized)
    async def _unauthorized(request: Request, exc: Exception) -> JSONResponse:
        return _envelope(
            401, "Incorrect API key provided.", "invalid_request_error", "invalid_api_key"
        )

    @app.exception_handler(BackendError)
    async def _backend(request: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, BackendError)
        if isinstance(exc, BackendTimeout):
            return _envelope(504, BACKEND_TIMEOUT_MESSAGE, "api_error", "backend_timeout")
        return _envelope(backend_status(exc), str(exc), "api_error", None)
