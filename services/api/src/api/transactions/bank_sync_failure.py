"""Parking a bank connection whose sync failed (the persistBankSyncFailure half of src/lib/bank-sync/persist-sync-result.ts
with its RPC, ported early by banking.api.01 in api.transactions.bank_sync). Core, because the Open Payments cron parks its
connections with it too; api.transactions.bank_sync hands it on.
"""

from collections.abc import Mapping
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db_error import db_error


async def recover_transaction(session: AsyncSession) -> bool:
  """Leave the session usable after a sync failed; True when its transaction was lost. A statement that failed outside a
  savepoint (or was cancelled halfway) leaves the transaction aborted, and every later write would be refused: only a full
  rollback recovers it, which takes everything since the last commit along. A rollback expires every instance in the
  session, and a caller may still read one, so the instances are detached first, keeping what they loaded."""
  try:
    async with session.begin_nested():
      await session.execute(text("SELECT 1"))
  except (SQLAlchemyError, OSError):
    session.expunge_all()
    await session.rollback()
    return True
  return False


async def persist_bank_sync_failure(session: AsyncSession, input_: Mapping[str, Any]) -> bool:
  """The persist_bank_sync_failure RPC: park the connection in 'expired'/'error' with the user message, unless a newer
  result, another session or another state has superseded the failed attempt. `input_`: {companyId, connectionId,
  sessionId, startedAt, status, message}."""
  try:
    async with session.begin_nested():
      invalid = (
        await session.execute(
          text("SELECT CAST(CAST(:s AS text) AS timestamptz) IS NULL OR CAST(CAST(:s AS text) AS timestamptz) > clock_timestamp() + interval '5 minutes'"),
          {"s": input_.get("startedAt")},
        )
      ).scalar_one()
      if invalid or input_.get("status") not in ("expired", "error") or input_.get("message") is None:
        raise db_error({"message": "BANK_SYNC_FAILURE_INVALID", "code": "22023"}, "Bank sync failure persistence")
      rows = (
        await session.execute(
          text("""UPDATE bank_connections
                     SET status = :st, error_message = :m, sync_result_started_at = CAST(CAST(:s AS text) AS timestamptz)
                   WHERE id = :id AND company_id = :c
                     AND session_id IS NOT DISTINCT FROM :sid
                     AND status IN ('active', 'error') AND superseded_by IS NULL
                     AND (sync_result_started_at IS NULL OR sync_result_started_at <= CAST(CAST(:s AS text) AS timestamptz))
                     AND (last_synced_at IS NULL OR last_synced_at <= CAST(CAST(:s AS text) AS timestamptz))
                   RETURNING 1"""),
          {
            "st": input_["status"],
            "m": input_["message"],
            "s": input_["startedAt"],
            "id": str(input_["connectionId"]),
            "c": str(input_["companyId"]),
            "sid": input_.get("sessionId"),
          },
        )
      ).all()
  except DBAPIError as e:
    raise db_error(e, "Bank sync failure persistence") from e
  return len(rows) > 0
