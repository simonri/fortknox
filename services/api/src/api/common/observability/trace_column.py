"""The trace_id column (migration 20261109090000) on the rows a request writes to pending_operations, business_events
and suggestion_log (port of lib/observability/trace-column.ts, platform.api.10)."""

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from api.agent.agent_reason import is_missing_column_error
from api.common.observability.trace_context import get_trace_id


def trace_id_column(trace_id: str | None) -> dict[str, str]:
  """The trace_id column of a row, for a payload to spread: `{}` without a trace, so a row written outside a request
  scope never names the column."""
  return {"trace_id": trace_id} if trace_id else {}


async def write_with_trace_id[R: Mapping[str, Any]](write: Callable[[str | None], Awaitable[R]]) -> R:
  """Write a row that may carry the current request's trace id. `write` builds its payload with
  trace_id_column(trace_id) and answers a result carrying its `error`. While the column is missing (the code is live
  before the migration that adds it) the row is written again without it, so the write itself never fails over it."""
  trace_id = get_trace_id() or None
  if not trace_id:
    return await write(None)
  first = await write(trace_id)
  return await write(None) if is_missing_column_error(first.get("error")) else first
