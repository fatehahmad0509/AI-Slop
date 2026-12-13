from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from slowapi.errors import RateLimitExceeded
from starlette.exceptions import HTTPException

CODES = {
    400: "bad_request",
    404: "not_found",
    405: "method_not_allowed",
    413: "payload_too_large",
    415: "unsupported_media_type",
    422: "validation_error",
    429: "rate_limited",
    502: "upstream_error",
}


def error_response(status: int, message: str, headers: dict | None = None) -> JSONResponse:
    code = CODES.get(status, "internal_error")
    return JSONResponse({"error": code, "message": message}, status_code=status, headers=headers)


class AppError(Exception):
    """Raise this anywhere to return a JSON error with the given status."""

    def __init__(self, status: int, message: str):
        self.status = status
        self.message = message


def register_error_handlers(app) -> None:
    @app.exception_handler(AppError)
    async def app_error(request, exc: AppError):
        return error_response(exc.status, exc.message)

    @app.exception_handler(HTTPException)
    async def http_error(request, exc: HTTPException):
        return error_response(exc.status_code, str(exc.detail), getattr(exc, "headers", None))

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc: RequestValidationError):
        first = exc.errors()[0]
        field = ".".join(str(p) for p in first["loc"] if p != "body" and not isinstance(p, int))
        message = first["msg"].removeprefix("Value error, ")
        return error_response(422, f"{field}: {message}" if field else message)

    @app.exception_handler(RateLimitExceeded)
    async def rate_limited(request, exc: RateLimitExceeded):
        retry_after = int(exc.limit.limit.get_expiry())  # length of the window, in seconds
        return error_response(
            429, "Too many requests. Please wait a bit and try again.", {"Retry-After": str(retry_after)}
        )
