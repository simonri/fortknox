"""Request trace context (port of lib/observability/trace-context.ts and trace-context-node.ts, platform.api.10,
ported early by platform.delta.03 for the route and cron doors).

One trace id per inbound request, bound at the doors (with_route_context, with_cron_context) and readable anywhere
below them without threading a parameter. The id is a W3C Trace Context trace-id (32 lowercase hex): taken from a
valid inbound `traceparent`, else minted here. A client-supplied id is a correlation hint, never an identity or an
authorization input. It is separate from the request id (`req_<uuid>`), which stays per door.

Accounted split the module in two so client bundles never loaded node:async_hooks; a ContextVar is both halves here.
"""

import secrets
from collections.abc import Awaitable, Callable
from contextvars import ContextVar

from starlette.requests import Request
from starlette.responses import Response

from api.common.js_regex import js_re

# The response header a door names the request's trace in.
TRACE_ID_HEADER = "X-Trace-Id"

# The W3C Trace Context request header.
TRACEPARENT_HEADER = "traceparent"

# version 00: exactly four lowercase-hex fields (W3C Trace Context, 3.2).
_TRACEPARENT_V00 = js_re(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}$")
_ALL_ZEROS = js_re(r"^0+$")

_trace: ContextVar[str | None] = ContextVar("request_trace_id", default=None)


def parse_traceparent(header: str | None) -> str | None:
  """The trace-id of a W3C `traceparent` value, or None when it is not a valid version-00 header: wrong version or
  field lengths, uppercase or non-hex characters, or an all-zero trace-id or parent-id (both invalid per spec)."""
  if not isinstance(header, str):
    return None
  match = _TRACEPARENT_V00.search(header)
  if not match:
    return None
  trace_id, parent_id = match.group(1), match.group(2)
  if _ALL_ZEROS.search(trace_id) or _ALL_ZEROS.search(parent_id):
    return None
  return trace_id


def new_trace_id() -> str:
  """A new trace-id: 16 random bytes as 32 lowercase hex, never all zeros."""
  while True:
    raw = secrets.token_bytes(16)
    if any(raw):
      return raw.hex()


def trace_id_from_request(request: Request) -> str:
  """The trace a door opens for a request: its valid `traceparent`, else a new one."""
  return parse_traceparent(request.headers.get(TRACEPARENT_HEADER)) or new_trace_id()


def stamp_trace_id_header(response: Response, trace_id: str) -> Response:
  """Name the trace on a response unless a nested door already did. A response whose headers refuse the change is
  returned as it is: the header is a convenience, never a reason to fail the request."""
  try:
    if not response.headers.get(TRACE_ID_HEADER):
      response.headers[TRACE_ID_HEADER] = trace_id
  except Exception:  # any refusal of the headers leaves the response unnamed, as the TS catch did
    pass
  return response


def get_trace_id() -> str | None:
  """The trace id of the current execution scope, if any."""
  return _trace.get()


async def run_with_trace[T](trace_id: str, fn: Callable[[], Awaitable[T]]) -> T:
  """Run `fn` with the given trace id visible to get_trace_id() across awaits."""
  token = _trace.set(trace_id)
  try:
    return await fn()
  finally:
    _trace.reset(token)


async def run_request_in_trace(trace_id: str, fn: Callable[[], Awaitable[Response]]) -> Response:
  """A door's handling of one request: run inside the request's trace scope, and name the trace on the response
  (X-Trace-Id) unless a nested door already named its own."""
  return stamp_trace_id_header(await run_with_trace(trace_id, fn), trace_id)
