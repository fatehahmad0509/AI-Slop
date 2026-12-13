import asyncio
import time

from fastapi import HTTPException
from starlette.types import ASGIApp, Receive, Scope, Send

from .config import get_settings
from .errors import error_response
from .rate_limit import charge_budget

_RATE_GRACE_SECONDS = 10.0  # length of the minimum-rate window


class BodySizeLimitMiddleware:
    """Rejects oversized or stalled POST bodies early (pure ASGI).

    Size: by Content-Length or by counting streamed bytes (413).
    Time: a hard total cap, a max silence between chunks and a minimum transfer rate per 10 s window (408).
    Both failures, and a disconnect before the body is complete, are charged to the client's rate-limit budget (they never reach the route
    decorator), so a client cannot repeat them for free.
    """

    def __init__(self, app: ASGIApp, limits: dict[str, int]):
        self.app = app
        self.limits = limits

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        limit = self.limits.get(scope.get("path", "")) if scope["type"] == "http" and scope["method"] == "POST" else None
        if limit is None:
            await self.app(scope, receive, send)
            return

        message = "Request body is too large."
        for name, value in scope["headers"]:
            if name == b"content-length":
                try:
                    too_big = int(value) > limit
                except ValueError:
                    too_big = False
                if too_big:
                    charge_budget(scope)
                    await error_response(413, "payload_too_large", message)(scope, receive, send)
                    return

        settings = get_settings()
        received = 0
        start = time.monotonic()
        total = settings.upload_read_timeout_seconds
        if scope["path"] == "/text":  # tiny JSON bodies: a much shorter total cap
            total = min(total, settings.text_read_timeout_seconds)
        deadline = start + total
        idle = settings.upload_idle_timeout_seconds
        min_rate = settings.upload_min_bytes_per_second
        body_done = False
        win_start, win_bytes = start, 0  # sliding minimum-rate window

        def timed_out():
            # Stalled/dripping upload: free the connection and the upload slot, and charge the client.
            charge_budget(scope)
            return HTTPException(status_code=408, detail="Timed out while receiving the request body.")

        async def limited_receive():
            nonlocal received, body_done, win_start, win_bytes
            if body_done:  # body complete: later calls only wait for http.disconnect
                return await receive()
            timeout = min(idle, deadline - time.monotonic())
            try:
                if timeout <= 0:
                    raise asyncio.TimeoutError
                msg = await asyncio.wait_for(receive(), timeout=timeout)
            except asyncio.TimeoutError:
                raise timed_out() from None
            if msg["type"] == "http.request":
                received += len(msg.get("body", b""))
                if received > limit:
                    charge_budget(scope)
                    # HTTPException so FastAPI's body parsing re-raises it instead of mapping to 400.
                    raise HTTPException(status_code=413, detail=message)
                if not msg.get("more_body", False):
                    body_done = True
                else:
                    # Minimum rate per window (not a lifetime average: a fast burst must not buy a drip).
                    now = time.monotonic()
                    win_bytes += len(msg.get("body", b""))
                    if now - win_start >= _RATE_GRACE_SECONDS:
                        if min_rate and win_bytes < min_rate * (now - win_start):
                            raise timed_out()
                        win_start, win_bytes = now, 0
            elif msg["type"] == "http.disconnect":
                # The client hung up before the body was complete: it never reaches the route
                # decorator (FastAPI answers 400), so charge it, or hanging up would be free.
                charge_budget(scope)
            return msg

        await self.app(scope, limited_receive, send)
