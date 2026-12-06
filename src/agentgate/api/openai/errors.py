"""OpenAI error envelope: {"error": {"message", "type", "code"}}.

Installed on the app so every failure the OpenAI routes can hit comes back in this shape.
"""

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from agentgate.api.openai.auth import Unauthorized
from agentgate.core.errors import BackendError, RequestRejected


def _envelope(status: int, message: str, error_type: str, code: str | None) -> JSONResponse:
    body: dict[str, Any] = {
        "error": {"message": message, "type": error_type, "code": code},
    }
    return JSONResponse(body, status_code=status)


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

    @app.exception_handler(Unauthorized)
    async def _unauthorized(request: Request, exc: Exception) -> JSONResponse:
        return _envelope(
            401, "Incorrect API key provided.", "invalid_request_error", "invalid_api_key"
        )

    @app.exception_handler(BackendError)
    async def _backend(request: Request, exc: Exception) -> JSONResponse:
        assert isinstance(exc, BackendError)
        # Pass through a real 4xx/5xx from upstream (e.g. 429 so SDKs back off); otherwise 502.
        status = exc.status_code if exc.status_code and exc.status_code >= 400 else 502
        return _envelope(status, str(exc), "api_error", None)
