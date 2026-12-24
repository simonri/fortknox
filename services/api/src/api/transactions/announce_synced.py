"""One transaction.synced for the rows an ingest inserted (port of src/lib/transactions/announce-synced.ts, ported early by
banking.api.11)."""

from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message, pg_row
from api.events.bus import event_bus
from api.events.types import TransactionSynced, event

SYNCED_ROWS_READ_CHUNK = 200
"""Ids per read of the inserted rows."""


async def announce_synced_transactions(
  session: AsyncSession,
  *,
  company_id: UUID | str,
  user_id: UUID | str,
  transaction_ids: Sequence[str],
  log: Any,
  context: Mapping[str, Any] | None = None,
) -> int:
  """announceSyncedTransactions: the rows read back by their ids in chunks and announced once; how many. Best effort: the rows
  are stored, so a failed read is logged as an error (the event's handlers never see these rows, and nothing asks again) and
  the event skipped, never raised. `log` needs error(message, meta); `context` holds ids for that line."""
  if not transaction_ids:
    return 0
  transactions: list[dict[str, Any]] = []
  try:
    async with session.begin_nested():
      for start in range(0, len(transaction_ids), SYNCED_ROWS_READ_CHUNK):
        rows = await session.execute(
          text("SELECT * FROM transactions WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))"),
          {"c": str(company_id), "ids": list(transaction_ids[start : start + SYNCED_ROWS_READ_CHUNK])},
        )
        transactions.extend(pg_row(row) for row in rows.mappings())
  except DBAPIError as error:
    log.error(  # noqa: TRY400 - logged as the TS log.error did
      "synced rows not announced: the read failed",
      {**(context or {}), "companyId": str(company_id), "rows": len(transaction_ids), "message": pg_error_message(error)},
    )
    return 0
  if not transactions:
    return 0
  await event_bus.emit(event(TransactionSynced(transactions=transactions, user_id=str(user_id), company_id=str(company_id))), session=session)
  return len(transactions)
