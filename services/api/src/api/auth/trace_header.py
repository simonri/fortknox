"""The request's trace id, told to the database for the audit rows a transaction writes (port of
src/lib/supabase/trace-header.ts).

Accounted's doors bind one trace id per request (lib/observability/trace-context), and the audit triggers cannot see
that scope: they run in the transaction. Its server clients therefore added the id to every PostgREST request as the
header x-accounted-trace; PostgREST handed request headers to the transaction (`request.headers`), and the kept
public.request_trace_id() reads it as the default of audit_log.trace_id. Every audited row a request wrote then named
the request.

Fortknox has no PostgREST in between: `apply_trace_id` writes the same header into the transaction's
`request.headers` setting (transaction-local, as PostgREST's was), merged with any header already there, so the kept
function reads it unchanged. A trace id is a correlation hint, never an identity, so it is applied on any session.
Outside a trace scope (None) or for an id that is not a trace id, nothing is set.
"""

import re

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

TRACE_HEADER = "x-accounted-trace"
"""The header the database reads (lower case, as PostgREST named it in request.headers)."""

_TRACE_ID = re.compile(r"[0-9a-f]{32}")
"""The form the database accepts; anything else is not sent."""


def trace_header_value(trace_id: str | None) -> str | None:
  """The trace id as the database takes it, or None when there is no scope or it is not a trace id."""
  if not trace_id or not _TRACE_ID.fullmatch(trace_id):
    return None
  return trace_id


_MERGE = text("""
  SELECT set_config(
    'request.headers',
    (COALESCE(CAST(NULLIF(current_setting('request.headers', true), '') AS jsonb), '{}'::jsonb)
      || jsonb_build_object(CAST(:name AS text), CAST(:value AS text)))::text,
    true)
""")


async def apply_trace_id(session: AsyncSession, trace_id: str | None) -> bool:
  """Name `trace_id` to the rest of the session's current transaction, as PostgREST's request.headers did for one
  request. True when it was set."""
  value = trace_header_value(trace_id)
  if value is None:
    return False
  await session.execute(_MERGE, {"name": TRACE_HEADER, "value": value})
  return True

