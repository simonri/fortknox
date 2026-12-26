import re
import uuid

import dramatiq
import structlog
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from api.worker import JobQueueManager

REQUEST_ID_HEADER = "X-Request-ID"
_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9-]{8,64}$")


class FlushEnqueuedWorkerJobsMiddleware:
  def __init__(self, app: ASGIApp) -> None:
    self.app = app

  async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
    if scope["type"] not in ("http", "websocket"):
      await self.app(scope, receive, send)
      return

    async with JobQueueManager.open(dramatiq.get_broker(), scope["state"]["redis"]):
      await self.app(scope, receive, send)


class RequestContextMiddleware:
  """Tags every log line of a request with its id and the calling client.

  The id is the client's X-Request-ID when it sent a sane one, so a report from
  the app can be matched to server logs; it's echoed back on the response.
  """

  def __init__(self, app: ASGIApp) -> None:
    self.app = app

  async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
    if scope["type"] != "http":
      await self.app(scope, receive, send)
      return

    headers = Headers(scope=scope)
    request_id = headers.get(REQUEST_ID_HEADER, "")
    if not _REQUEST_ID_PATTERN.match(request_id):
      request_id = uuid.uuid4().hex

    context = {"request_id": request_id}
    if platform := headers.get("X-Client-Platform"):
      context["client"] = f"{platform[:16]}/{headers.get('X-Client-Version', '?')[:16]}+{headers.get('X-Client-Build', '?')[:16]}"

    async def send_with_id(message: Message) -> None:
      if message["type"] == "http.response.start":
        headers = MutableHeaders(scope=message)
        # A route that answers with its own id (Accounted's req_ envelope requestId, #1996) keeps it.
        if REQUEST_ID_HEADER not in headers:
          headers[REQUEST_ID_HEADER] = request_id
      await send(message)

    with structlog.contextvars.bound_contextvars(**context):
      await self.app(scope, receive, send_with_id)


# No endpoint takes more than an upload's cap, so a body past these is refused before anything reads it into memory.
MAX_BODY_BYTES = 32 * 1024 * 1024
# Paths allowed a larger body than MAX_BODY_BYTES, such as a bulk import.
_LARGE_BODY_PATHS: dict[str, int] = {}
# Path prefixes allowed a larger body. The storage proxy's signed uploads have a 50 MB cap of their own, answered
# with its own envelope (STORAGE_PROXY_BODY_TOO_LARGE), so this backstop sits above it; an SIE file's signed upload has the
# same cap.
_LARGE_BODY_PREFIXES: dict[str, int] = {"/storage/upload/": 64 * 1024 * 1024, "/storage/v1/object/upload/sign/sie-files/": 64 * 1024 * 1024}


def body_limit(path: str) -> int:
  if path in _LARGE_BODY_PATHS:
    return _LARGE_BODY_PATHS[path]
  return next((limit for prefix, limit in _LARGE_BODY_PREFIXES.items() if path.startswith(prefix)), MAX_BODY_BYTES)


class BodySizeLimitMiddleware:
  """413 for a declared Content-Length over the limit; a body streamed without one ends at the limit as if the client
  had gone away, so no reader (the idempotency middleware buffers whole bodies) holds more than the limit."""

  def __init__(self, app: ASGIApp) -> None:
    self.app = app

  async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
    if scope["type"] != "http":
      await self.app(scope, receive, send)
      return

    limit = body_limit(scope["path"])
    declared = Headers(scope=scope).get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
      response = JSONResponse(status_code=413, content={"error": "PayloadTooLarge", "detail": f"The request body is over {limit // (1024 * 1024)} MB."})
      await response(scope, receive, send)
      return

    received = 0

    async def limited() -> Message:
      nonlocal received
      message = await receive()
      if message["type"] == "http.request":
        received += len(message.get("body", b""))
        if received > limit:
          return {"type": "http.disconnect"}
      return message

    await self.app(scope, limited, send)
