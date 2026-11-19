"""A connection's enabled accounts synced together: the `Promise.all(accounts.map(syncAccountTransactions))` that
index.ts (POST /sync, the PATCH /accounts initial backfill) and lib/trigger-sync.ts ran.

One AsyncSession cannot run statements concurrently, so the accounts sync in order. Each runs in its own savepoint, so
a failing account (a database error included) leaves the session usable for the next. As with Promise.all, every
account's sync runs to the end even when one fails: the TS's rejected Promise.all left the other syncs running, and
their imports landed. The error re-raised is the first by account order (Promise.all rejected with the first by
time), and the failing account's own writes roll back to its savepoint.

CONTINUE_INITIAL_BACKFILL_ACTOR names the worker job that carries on an inline initial backfill that lost its 60 s race
(api.open_banking.jobs), the TS's syncPromise left running past the response.
"""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.open_banking import sync

CONTINUE_INITIAL_BACKFILL_ACTOR = "open_banking.continue_initial_backfill"


async def sync_all_accounts(
  session: AsyncSession,
  company_id: str,
  user_id: str,
  connection_id: str,
  accounts: list[dict[str, Any]],
  from_date: str,
  to_date: str,
  ingest: Any,
  options: dict[str, Any],
) -> list[dict[str, Any]]:
  """The per-account SyncResults in account order; raises the first account's error once every account has run."""
  results: list[dict[str, Any]] = []
  first_error: Exception | None = None
  for account in accounts:
    try:
      async with session.begin_nested():
        results.append(await sync.sync_account_transactions(session, company_id, user_id, connection_id, account, from_date, to_date, ingest, options))
    except Exception as error:
      if first_error is None:
        first_error = error
  if first_error is not None:
    raise first_error
  return results
