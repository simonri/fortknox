"""Stubs of src/lib/observability/trace-context.ts and trace-context-node.ts (platform) until platform ports them."""

from collections.abc import Awaitable, Callable

from starlette.requests import Request
from starlette.responses import Response

from api.common.port_stub import PortStub


def trace_id_from_request(request: Request) -> str:
  """The trace a door opens for a request: its valid `traceparent`, else a new one."""
  raise PortStub("src/lib/observability/trace-context.ts:traceIdFromRequest")


def get_trace_id() -> str | None:
  """The trace id of the current async execution scope, if any."""
  raise PortStub("src/lib/observability/trace-context.ts:getTraceId")


async def run_with_trace[T](trace_id: str, fn: Callable[[], Awaitable[T]]) -> T:
  """Run `fn` in the trace scope of `trace_id`."""
  raise PortStub("src/lib/observability/trace-context-node.ts:runWithTrace")


async def run_request_in_trace(trace_id: str, fn: Callable[[], Awaitable[Response]]) -> Response:
  """Run a request's handling in the trace scope and name the trace on the response (X-Trace-Id)."""
  raise PortStub("src/lib/observability/trace-context-node.ts:runRequestInTrace")
