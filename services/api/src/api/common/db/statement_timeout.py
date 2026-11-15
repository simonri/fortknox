"""Port of `public.pre_request_statement_timeout()` (db_objects platform, python_service).

Accounted's PostgREST ran it as the db_pre_request hook: for the long SIE RPCs it raised statement_timeout for that
request's transaction above the role default, by RPC path:

- import_sie_chunk, reconcile_sie_import: 30s
- import_sie_journal_entries: 60s
- replace_sie_import, undo_sie_import: 290s

Fortknox has no PostgREST. The ported SIE services (import_export, and the bookkeeping engine's
import_sie_journal_entries) call `apply_rpc_statement_timeout(session, "<rpc name>")` at the start of their transaction;
it sets the same value with `SET LOCAL` semantics (set_config(..., true)), so it ends with the transaction as before.
Any other name leaves the timeout alone, as the hook did for every other path.
"""

from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

RPC_STATEMENT_TIMEOUTS: Final[dict[str, str]] = {
  "import_sie_chunk": "30s",
  "reconcile_sie_import": "30s",
  "import_sie_journal_entries": "60s",
  "replace_sie_import": "290s",
  "undo_sie_import": "290s",
}


async def apply_rpc_statement_timeout(session: AsyncSession, rpc_name: str) -> None:
  """Raise statement_timeout for the rest of the current transaction when `rpc_name` is one of the long SIE RPCs."""
  timeout = RPC_STATEMENT_TIMEOUTS.get(rpc_name)
  if timeout is not None:
    await session.execute(text("SELECT set_config('statement_timeout', :t, true)"), {"t": timeout})
