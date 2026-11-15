"""Server-side error capture for PostHog Error Tracking (port of onRequestError in src/instrumentation.ts).

Every exception that escapes a route is captured, then re-raised so the normal 500 path (and Sentry) still runs.
The distinct id comes from the `X-POSTHOG-DISTINCT-ID` header posthog-js attaches to same-origin fetches
(`tracing_headers` in apps/web/src/lib/analytics/instrumentation-client.ts), which links a server error back to the
user's session replay; without it the error is still captured, unattributed.

A client that went away mid-request is not an exception and is skipped (Accounted's isClientDisconnectError; in
Starlette that is ClientDisconnect).
"""

from starlette.datastructures import Headers
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Receive, Scope, Send

from api.common.analytics.posthog_server import aflush_analytics, get_posthog_server


async def capture_request_error(error: BaseException, scope: Scope) -> None:
  if isinstance(error, ClientDisconnect):
    return
  try:
    posthog = get_posthog_server()
    if posthog is None:
      return
    distinct_id = Headers(scope=scope).get("x-posthog-distinct-id")
    posthog.capture_exception(
      error if isinstance(error, Exception) else Exception(str(error)),
      distinct_id=distinct_id,
      properties={"path": scope.get("path"), "method": scope.get("method")},
    )
    await aflush_analytics()
  except Exception:
    pass  # Telemetry must never turn a handled error into a second failure.


class PostHogRequestErrorMiddleware:
  def __init__(self, app: ASGIApp) -> None:
    self.app = app

  async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
    if scope["type"] != "http":
      await self.app(scope, receive, send)
      return
    try:
      await self.app(scope, receive, send)
    except Exception as e:
      await capture_request_error(e, scope)
      raise
