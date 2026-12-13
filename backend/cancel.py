import asyncio

from fastapi import Request

from .errors import AppError


class ClientDisconnectedError(AppError):
    # nginx-style "client closed request"; nobody is listening, the code only shows up in the access log.
    status_code, code = 499, "client_closed_request"


async def run_until_disconnect(request: Request, coro):
    """Await `coro`, but cancel it (closing the upstream Groq connection) if the client goes away.

    Without this, an aborted browser request keeps its per-client slot until the model answers.
    Call only after the request body has been fully read: the watcher then only ever sees
    the final `http.disconnect` message.
    """
    task = asyncio.ensure_future(coro)

    async def watch():
        while True:
            message = await request.receive()
            if message["type"] == "http.disconnect":
                return

    watcher = asyncio.ensure_future(watch())
    try:
        await asyncio.wait({task, watcher}, return_when=asyncio.FIRST_COMPLETED)
        if task.done():
            return task.result()
        task.cancel()
        await asyncio.wait({task})  # let the upstream call unwind and close its connection
        raise ClientDisconnectedError("Client disconnected.")
    finally:
        watcher.cancel()
        if not task.done():
            task.cancel()
