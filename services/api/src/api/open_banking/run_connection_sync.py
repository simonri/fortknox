"""One bank connection's sync, shared by every door that starts one (port of
src/extensions/general/enable-banking/lib/run-connection-sync.ts, ported early by banking.delta.07): the "Synka nu" route,
the initial backfill after the account picker, the agent-triggered sync, and the daily cron.

The doors differ only in what surrounds a sync: who may ask, how far back, the lease in front of it, and how a failure
is answered. What a sync is lives here once:
- the SIE-overlap guard: a window a completed SIE import already covers is never auto-categorised, only linked;
- the fetch options (raw insert for a viewer, the deepest history for a window of 30 days or more);
- the accounts' fetches (api.open_banking.sync_all: one session cannot run them in parallel);
- after an overlapping import, the unattended reconciliation sweep over the fetched accounts;
- persisting the result. A first sync completes only when every account was read to its end: a truncated read leaves the
  first import owed, so the cron asks again (PH 195);
- announcing the rows it inserted, once (transaction.synced).

A failure raises: each door maps it to its own answer.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_row
from api.bookkeeping.sie_import_in_place import SIE_IMPORT_IN_PLACE_SQL
from api.common.abort import abort_error
from api.common.logger import create_logger
from api.events.bus import event_bus
from api.events.types import TransactionSynced, event
from api.open_banking.initial_sync_error import INITIAL_SYNC_TIMEOUT
from api.open_banking.sync_all import sync_all_accounts
from api.transactions import bank_sync
from api.transactions.post_sync_sweep import sweep_after_overlapping_sync

error_log = create_logger("enable-banking/run-connection-sync")

LONGEST_STRATEGY_MIN_DAYS = 30
"""A window this long or longer asks the bank for its deepest history."""


@dataclass
class ConnectionSyncOutcome:
  """`history_from`: when a bank refused the window and answered a narrower one, the date from which every account is
  complete (#2202). `truncated`: at least one account's read stopped while the bank still had pages. `not_booked`: entries
  the banks sent that are not booked yet (PH 221). `other_currency`: booked entries in another currency than their
  account's, set aside (crm#1767)."""

  results: list[dict[str, Any]]
  imported: int
  duplicates: int
  errors: int
  returned_min: str | None
  returned_max: str | None
  history_from: str | None
  sie_overlap: bool
  auto_matched: int
  truncated: bool
  not_booked: int
  other_currency: int
  completed_at: str


async def run_connection_sync(
  session: AsyncSession,
  *,
  company_id: str,
  user_id: str,
  connection: dict[str, Any],
  accounts: list[dict[str, Any]],
  from_date: str,
  to_date: str,
  lookback_days: float,
  started_at: str,
  log: Any,
  first_sync: bool = False,
  raw_insert_only: bool = False,
  ingest: Any = None,
  signer: dict[str, str | None] | None = None,
  fetch_timeout_s: float | None = None,
  on_timeout: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> ConnectionSyncOutcome:
  """runConnectionSync. `connection`: {id, session_id, bank_name}. `accounts` are the ones the door kept (is_synced_account).
  `signer` is the person who asked, never set by the cron or the agent sync.

  `fetch_timeout_s`: give up on the bank after this long, with INITIAL_SYNC_TIMEOUT; nothing is persisted. The TS's
  fetches kept running past it; here they are cancelled and `on_timeout` is awaited with their sync options, for the
  door to carry them on (a worker job)."""
  connection_id = str(connection["id"])
  overlap_params = {"c": company_id, "f": from_date}
  sie_import_id: str | None = None
  sie_overlap = False
  try:
    async with session.begin_nested():
      row = (
        await session.execute(
          text(f"""SELECT id FROM sie_imports WHERE company_id = CAST(:c AS uuid) AND {SIE_IMPORT_IN_PLACE_SQL}
                    AND fiscal_year_end >= CAST(CAST(:f AS text) AS date) LIMIT 1"""),
          overlap_params,
        )
      ).first()
    sie_import_id = str(row.id) if row is not None else None
    sie_overlap = row is not None
  except DBAPIError as overlap_error:
    # An unanswered check counts as an overlap: auto-categorizing rows an import already booked, or skipping the sweep
    # that links them, is what books them twice (crm#1282); suppressing and sweeping costs nothing.
    sie_overlap = True
    error_log.error(
      "SIE overlap check failed: treating the window as covered by an import",
      {
        "connectionId": connection_id,
        "companyId": company_id,
        "code": getattr(overlap_error.orig, "sqlstate", None),
        "message": str(overlap_error.orig),
      },
    )
  if sie_import_id is not None:
    log.info(
      "SIE import overlap detected: suppressing auto-categorization",
      {"connectionId": connection_id, "sieImportId": sie_import_id, "fromDate": from_date, "toDate": to_date},
    )

  options: dict[str, Any] = {
    **({"skipAutoCategorization": True} if sie_overlap else {}),
    **({"rawInsertOnly": True} if raw_insert_only else {}),
    **({"strategy": "longest"} if first_sync or lookback_days >= LONGEST_STRATEGY_MIN_DAYS else {}),
    **({"signer": signer} if signer else {}),
    **({"bankName": connection["bank_name"]} if connection.get("bank_name") else {}),
  }

  fetches = sync_all_accounts(session, company_id, user_id, connection_id, accounts, from_date, to_date, ingest, options)
  if fetch_timeout_s:
    try:
      async with asyncio.timeout(fetch_timeout_s) as race:
        results = await fetches
    except TimeoutError as error:
      if not race.expired():
        # The bank read's own timeout, not the lost race: a failed sync, with the message fetch's abort carried.
        if str(error):
          raise
        raise TimeoutError(abort_error().message) from error
      if on_timeout is not None:
        await on_timeout(options)
      raise RuntimeError(INITIAL_SYNC_TIMEOUT) from None
  else:
    results = await fetches

  imported = sum(r["imported"] for r in results)
  returned_min = min((r["returnedMinBookingDate"] for r in results if r.get("returnedMinBookingDate")), default=None)
  returned_max = max((r["returnedMaxBookingDate"] for r in results if r.get("returnedMaxBookingDate")), default=None)
  truncated = any(r.get("truncated") is True for r in results)
  if truncated:
    log.warn(
      "Bank read stopped before the bank ran out of pages: the window is incomplete",
      {"connectionId": connection_id, "firstSync": first_sync, "fromDate": from_date, "toDate": to_date},
    )

  # A viewer cannot update transactions, so a viewer's sync never sweeps.
  auto_matched = 0
  if sie_overlap and imported > 0 and not raw_insert_only:
    auto_matched = await sweep_after_overlapping_sync(
      session,
      company_id=company_id,
      user_id=user_id,
      connection_id=connection_id,
      ledger_accounts=[a.get("ledger_account") for a in accounts],
      from_date=from_date,
      to_date=to_date,
      returned_min=returned_min,
      log=log,
    )

  completed_at = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
  persisted: dict[str, Any] = {
    "companyId": company_id,
    "connectionId": connection_id,
    "sessionId": connection.get("session_id"),
    "startedAt": started_at,
    "completedAt": completed_at,
    "accounts": accounts,
  }
  # A truncated first import stays owed (initial_sync_completed_at NULL): the cron runs the first import again.
  if first_sync and not truncated:
    persisted["initialSync"] = {"requestedFrom": from_date, "returnedMin": returned_min, "returnedMax": returned_max, "lookbackDays": lookback_days}
  await bank_sync.persist_bank_sync_result(session, persisted)

  # After the sweep and the persist: a row the sweep linked arrives linked, and a sync whose result was refused announces
  # nothing. A viewer's raw insert announces nothing either.
  transaction_ids = [str(i) for r in results for i in (r.get("transactionIds") or [])]
  if transaction_ids and not raw_insert_only:
    await _announce_synced_rows(session, company_id, user_id, connection_id, transaction_ids, log)

  return ConnectionSyncOutcome(
    results=results,
    imported=imported,
    duplicates=sum(r["duplicates"] for r in results),
    errors=sum(r["errors"] for r in results),
    returned_min=returned_min,
    returned_max=returned_max,
    history_from=max((r["effectiveFromDate"] for r in results if r.get("historyNarrowed") and r.get("effectiveFromDate")), default=None),
    sie_overlap=sie_overlap,
    auto_matched=auto_matched,
    truncated=truncated,
    not_booked=sum(r.get("notBooked") or 0 for r in results),
    other_currency=sum(r.get("otherCurrency") or 0 for r in results),
    completed_at=completed_at,
  )


async def _announce_synced_rows(session: AsyncSession, company_id: str, user_id: str, connection_id: str, transaction_ids: list[str], log: Any) -> None:
  """One transaction.synced for the rows a sync inserted, read by their ids. Best effort: the rows are stored and the sync
  persisted, so a failed read is logged and the event skipped."""
  try:
    async with session.begin_nested():
      rows = (
        (
          await session.execute(
            text("SELECT * FROM transactions WHERE company_id = CAST(:c AS uuid) AND id = ANY(CAST(:ids AS uuid[]))"),
            {"c": company_id, "ids": transaction_ids},
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as error:
    log.warn("synced rows not announced: the read failed", {"connectionId": connection_id, "rows": len(transaction_ids), "message": str(error.orig)})
    return
  if not rows:
    return
  await event_bus.emit(event(TransactionSynced(transactions=[pg_row(dict(r)) for r in rows], user_id=user_id, company_id=company_id)), session=session)
