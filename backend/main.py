import logging

from fastapi import FastAPI, Request, Response
from fastapi.staticfiles import StaticFiles
from starlette.formparsers import MultiPartParser

from .config import BASE_DIR, get_settings
from .errors import error_response, register_error_handlers
from .rate_limit import limiter
from .routes import image as image_routes
from .routes.image import MAX_BODY_BYTES
from .routes import text as text_routes
from .routes.text import MAX_TEXT_BODY_BYTES

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("aislop")


# Starlette moves uploads bigger than this to a temp file. Keep it above the largest body
# so uploads stay in memory and never touch the disk. Routes enforce the limit with max_body_size.
MultiPartParser.spool_max_size = MAX_BODY_BYTES + 1024 * 1024

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' blob: data:; style-src 'self'; script-src 'self'; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


def create_app() -> FastAPI:
    get_settings()  # fail at startup on bad settings (e.g. a typo in RATE_LIMIT)
    app = FastAPI(title="AISlop", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.limiter = limiter
    register_error_handlers(app)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        # Reject huge bodies early, turn crashes into a JSON 500, add security headers.
        limit = MAX_TEXT_BODY_BYTES if request.url.path == "/text" else MAX_BODY_BYTES
        if int(request.headers.get("content-length") or 0) > limit:
            response = error_response(413, "Content Too Large")
        else:
            try:
                response = await call_next(request)
            except Exception as exc:
                logger.error("Unhandled error on %s: %s", request.url.path, type(exc).__name__)
                response = error_response(500, "Internal server error.")
        response.headers.update(SECURITY_HEADERS)
        return response

    # Used by UptimeRobot / Render. No rate limit, no Groq.
    @app.api_route("/health", methods=["GET", "HEAD"], include_in_schema=False)
    async def health() -> Response:
        return Response("OK", media_type="text/plain", headers={"Cache-Control": "no-store"})

    app.include_router(text_routes.router)
    app.include_router(image_routes.router)
    # Must be last, otherwise "/" would shadow the routes above.
    app.mount("/", StaticFiles(directory=BASE_DIR / "frontend", html=True), name="frontend")
    return app


app = create_app()
