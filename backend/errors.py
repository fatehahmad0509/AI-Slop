import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger("aislop")

_STATUS_CODES = {
    400: "bad_request",
    404: "not_found",
    405: "method_not_allowed",
    408: "request_timeout",
    413: "payload_too_large",
    415: "unsupported_media_type",
    422: "validation_error",
    429: "rate_limited",
    502: "upstream_error",
    503: "busy",
}


def error_response(status: int, code: str, message: str, headers: dict | None = None) -> JSONResponse:
    return JSONResponse({"error": code, "message": message}, status_code=status, headers=headers)


class AppError(Exception):
    status_code = 500
    code = "internal_error"

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class BadRequestError(AppError):
    status_code, code = 400, "bad_request"


class PayloadTooLargeError(AppError):
    status_code, code = 413, "payload_too_large"


class UnsupportedMediaTypeError(AppError):
    status_code, code = 415, "unsupported_media_type"


class BusyError(AppError):
    status_code, code = 503, "busy"


class UpstreamError(AppError):
    status_code, code = 502, "upstream_error"


async def _app_error_handler(request: Request, exc: AppError) -> JSONResponse:
    return error_response(
        exc.status_code, exc.code, exc.message, {"Retry-After": "5"} if exc.status_code == 503 else None
    )


async def _http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    code = _STATUS_CODES.get(exc.status_code, "http_error")
    message = exc.detail if isinstance(exc.detail, str) and exc.detail else "Request failed."
    return error_response(exc.status_code, code, message, getattr(exc, "headers", None))


async def _validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    errors = exc.errors()
    # Malformed JSON body is a 400, not a schema (422) problem.
    if any(e.get("type") == "json_invalid" for e in errors):
        return error_response(400, "bad_request", "Request body is not valid JSON.")
    parts = []
    for e in errors[:5]:
        loc = ".".join(str(p) for p in e.get("loc", ()) if p not in ("body",))
        msg = str(e.get("msg", "invalid")).removeprefix("Value error, ")
        parts.append(f"{loc}: {msg}" if loc else msg)
    return error_response(422, "validation_error", "; ".join(parts) or "Invalid request.")


async def _unhandled_handler(request: Request, exc: Exception) -> JSONResponse:
    # Log type only: no stack trace, request body or secrets in logs or responses.
    logger.error("Unhandled error on %s: %s", request.url.path, type(exc).__name__)
    return error_response(500, "internal_error", "Internal server error.")


class CatchAllMiddleware:
    """Outermost pure-ASGI guard. Starlette's ServerErrorMiddleware re-raises after sending the 500,
    which makes uvicorn log a full traceback; here we log the exception type only and swallow it."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        started = False

        async def tracked_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, tracked_send)
        except Exception as exc:  # noqa: BLE001
            logger.error("Unhandled error on %s: %s", scope.get("path", "?"), type(exc).__name__)
            if scope["type"] == "http" and not started:
                await error_response(500, "internal_error", "Internal server error.")(scope, receive, send)


def register_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(AppError, _app_error_handler)
    app.add_exception_handler(StarletteHTTPException, _http_exception_handler)
    app.add_exception_handler(RequestValidationError, _validation_handler)
    app.add_exception_handler(Exception, _unhandled_handler)
