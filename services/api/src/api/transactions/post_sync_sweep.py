"""After a bank sync whose window a completed SIE import already covers, link the new rows to the verifikat that already
describe them (port of src/lib/bank-sync/post-sync-sweep.ts, ported early by banking.delta.07). Shared by both
aggregators' runners, so an imported history never lands as unhandled rows on one of them (crm#1282).

Only the ledger accounts the sync fetched, each in its own cash-account scope (#1290), from the oldest date the bank
returned when it over-returned history. The summary is stamped on the connection (last_sie_sweep). Non-critical for the
sync: a failure counts 0 and is logged as an error, since those rows sit unhandled next to the verifikat that already
book them and are never swept again.
"""

import json
from collections.abc import Iterable
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.reconciliation import service as reconciliation

error_log = create_logger("bank-sync/post-sync-sweep")


async def sweep_after_overlapping_sync(
  session: AsyncSession,
  *,
  company_id: str,
  user_id: str,
  connection_id: str,
  ledger_accounts: Iterable[str | None],
  from_date: str,
  to_date: str,
  returned_min: str | None,
  log: Any,
) -> int:
  """sweepAfterOverlappingSync: the number of rows linked to existing verifikat. `returned_min` is the oldest booking
  date the bank returned, when it said; `log` needs info(message, meta)."""
  sweep_from = returned_min if returned_min and returned_min < from_date else from_date
  ledgers = list(dict.fromkeys(ledger for ledger in ledger_accounts if isinstance(ledger, str) and ledger))
  try:
    async with session.begin_nested():
      sweep = await reconciliation.run_unattended_reconciliation_sweep(
        session, company_id, user_id, date_from=sweep_from, date_to=to_date, ledger_accounts=ledgers
      )
    try:
      async with session.begin_nested():
        await session.execute(
          text("UPDATE bank_connections SET last_sie_sweep = CAST(:s AS jsonb) WHERE id = CAST(:id AS uuid)"),
          {"s": json.dumps(reconciliation.to_sweep_summary(sweep, date_from=sweep_from, date_to=to_date)), "id": connection_id},
        )
    except DBAPIError as stamp_error:
      error_log.error(
        "Post-sync reconciliation summary not stamped",
        {"connectionId": connection_id, "companyId": company_id, "code": getattr(stamp_error.orig, "sqlstate", None), "message": str(stamp_error.orig)},
      )
    if sweep.applied > 0 or sweep.skipped_below_threshold > 0:
      log.info(
        "Post-sync reconciliation linked imported rows to existing verifikat",
        {
          "connectionId": connection_id,
          "applied": sweep.applied,
          "skippedBelowThreshold": sweep.skipped_below_threshold,
          "accounts": [{"accountNumber": a.account_number, "applied": a.applied, "skippedBelowThreshold": a.skipped_below_threshold} for a in sweep.accounts],
        },
      )
    return sweep.applied
  except Exception as sweep_error:
    error_log.error("Post-sync reconciliation sweep failed", {"connectionId": connection_id, "companyId": company_id, "message": str(sweep_error)})
    return 0
