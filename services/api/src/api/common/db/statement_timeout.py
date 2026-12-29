"""Port of `public.pre_request_statement_timeout()` (db_objects platform, python_service).

Accounted's PostgREST ran it as the db_pre_request hook: for the long RPCs it raised statement_timeout for that
request's transaction above the role default, by RPC path: import_sie_chunk, reconcile_sie_import,
build_ledger_account_days and rollup_agent_telemetry get 30s (the pin, 20261024101847; the legacy SIE RPCs and their
60s/290s entries went with 20261012100200).

Fortknox has no PostgREST. The ported services call `apply_rpc_statement_timeout(session, "<rpc name>")` at the
start of their transaction;
it sets the same value with `SET LOCAL` semantics (set_config(..., true)), so it ends with the transaction as before.
Any other name leaves the timeout alone, as the hook did for every other path.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

RPC_STATEMENT_TIMEOUTS: Final[dict[str, str]] = {
  "import_sie_chunk": "30s",
  "reconcile_sie_import": "30s",
  "build_ledger_account_days": "30s",
  "rollup_agent_telemetry": "30s",
}


async def apply_rpc_statement_timeout(session: AsyncSession, rpc_name: str) -> None:
  """Raise statement_timeout for the rest of the current transaction when `rpc_name` is one of the long RPCs."""
  timeout = RPC_STATEMENT_TIMEOUTS.get(rpc_name)
  if timeout is not None:
    await session.execute(text("SELECT set_config('statement_timeout', :t, true)"), {"t": timeout})


@asynccontextmanager
async def function_statement_timeout(session: AsyncSession, timeout: str) -> AsyncIterator[None]:
  """A SQL function's own `SET statement_timeout`: for each statement in the block, then the caller's value again. The
  caller holds the savepoint, whose rollback restores the value when the block raises."""
  previous = await session.scalar(text("SELECT current_setting('statement_timeout')"))
  await session.execute(text("SELECT set_config('statement_timeout', :t, true)"), {"t": timeout})
  yield
  await session.execute(text("SELECT set_config('statement_timeout', :t, true)"), {"t": previous})
