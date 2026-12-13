import logging
import time

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.formparsers import MultiPartParser

from .config import BASE_DIR, get_settings
from .body_limit import BodySizeLimitMiddleware
from .errors import CatchAllMiddleware, register_error_handlers
from .image_utils import MAX_IMAGE_BYTES
from .rate_limit import UploadGuardMiddleware, register_rate_limit
from .security_headers import SecurityHeadersMiddleware
from .routes import image as image_routes
from .routes import text as text_routes

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("aislop")

FRONTEND_DIR = BASE_DIR / "frontend"

# Multipart overhead allowance on top of the 10 MB image; text bodies are tiny.
MAX_IMAGE_BODY = MAX_IMAGE_BYTES + 512 * 1024
MAX_TEXT_BODY = 100 * 1024

# Starlette spools uploads to a temp FILE once they exceed this size. Keep it above the
# largest accepted body so uploads always stay in memory and never touch the disk.
MultiPartParser.spool_max_size = MAX_IMAGE_BODY + 1024 * 1024


def create_app() -> FastAPI:
    settings = get_settings()
    if settings.max_inflight_body_bytes < MAX_IMAGE_BODY:
        # Otherwise every valid upload above the limit would get 503 busy forever.
        raise ValueError(
            f"MAX_INFLIGHT_BODY_BYTES ({settings.max_inflight_body_bytes}) must be at least the largest "
            f"accepted /image body ({MAX_IMAGE_BODY} bytes)."
        )
    app = FastAPI(title="AISlop", docs_url=None, redoc_url=None, openapi_url=None)

    app.add_middleware(
        BodySizeLimitMiddleware, limits={"/image": MAX_IMAGE_BODY, "/text": MAX_TEXT_BODY}
    )
    # Outside the body limiter so an exhausted budget / full upload slots reject before any body is read.
    app.add_middleware(UploadGuardMiddleware, paths={"/image", "/text"})

    @app.middleware("http")
    async def access_log(request: Request, call_next):
        start = time.perf_counter()
        response = await call_next(request)
        logger.info(
            "%s %s -> %s (%.0f ms)",
            request.method,
            request.url.path,
            response.status_code,
            (time.perf_counter() - start) * 1000,
        )
        return response

    register_error_handlers(app)
    app.add_middleware(CatchAllMiddleware)  # must wrap every middleware that can raise
    if settings.cors_origin_list:  # same-origin frontend needs no CORS; off unless configured
        # Outside CatchAll so its 500 (and the guard's early 429/503) carry CORS headers; preflights are
        # answered here and never reach the guards, the router or the rate limiter.
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origin_list,
            allow_credentials=False,
            allow_methods=["POST", "GET", "HEAD", "OPTIONS"],
            allow_headers=["Content-Type"],
            expose_headers=["Retry-After"],
            max_age=600,
        )
    app.add_middleware(SecurityHeadersMiddleware)  # added last = outermost; covers error responses too
    register_rate_limit(app)

    # Liveness probe for UptimeRobot (HEAD) / Render / Docker (GET). Deliberately inert: no Groq, no
    # settings, no I/O, no rate-limit decorator. Must be registered before the "/" static mount.
    @app.api_route("/health", methods=["GET", "HEAD"], include_in_schema=False)
    async def health() -> Response:
        return Response("OK", media_type="text/plain", headers={"Cache-Control": "no-store"})

    app.include_router(text_routes.router)
    app.include_router(image_routes.router)

    # API routers are registered above this line in later phases; the static mount
    # must stay last so "/" does not shadow POST /image and POST /text.
    app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
    return app


app = create_app()
