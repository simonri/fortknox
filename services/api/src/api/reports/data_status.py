"""How far a report's numbers can be trusted, returned next to them (port of src/lib/reports/data-status.ts).

Company-wide by design: on a report filtered by dimensions or an account range every count still covers the whole company over
the date range. Only signals that can change a figure belong here, so a missing underlag does not."""

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.cash_accounts.twins import superseded_twins
from api.common.composition.reconciliation_signoffs import RECONCILIATION_SIGNOFFS
from api.common.composition.unbooked_bank_lines import UNBOOKED_BANK_LINES
from api.common.dates import previous_month_end_iso, today_iso_stockholm
from api.reports.repository import ReportRepository

log = structlog.get_logger("report-data-status")

# An active bank feed older than this is called out when the range reaches past it.
STALE_SYNC = timedelta(hours=36)


async def build_report_data_status(
  session: AsyncSession, company_id: UUID | str, *, period_id: str, from_date: str | None = None, to_date: str | None = None, now: datetime | None = None
) -> dict[str, Any]:
  """buildReportDataStatus over [from_date, to_date] (default the period's own dates). Never raises: a report still answers when a
  trust signal cannot be read, as {unavailable: True, reason}."""
  try:
    async with session.begin_nested():
      return await _build(session, company_id, period_id, from_date, to_date, now or datetime.now(UTC))
  except Exception as error:
    return _unavailable(company_id, error)


async def build_range_data_status(
  session: AsyncSession, company_id: UUID | str, *, from_date: str, to_date: str, now: datetime | None = None
) -> dict[str, Any] | None:
  """buildRangeDataStatus: the status of a range that is no fiscal period's own (a momsperiod), on the period that holds its last
  day. None when no period holds the whole range."""
  try:
    async with session.begin_nested():
      with _reading("fiscal period read"):
        period = (
          await session.execute(
            text("""
              SELECT id, period_start::text AS period_start FROM fiscal_periods WHERE company_id = CAST(:c AS uuid)
              AND period_start <= CAST(CAST(:to AS text) AS date) AND period_end >= CAST(CAST(:to AS text) AS date) ORDER BY period_start DESC LIMIT 1
            """),
            {"c": str(company_id), "to": to_date},
          )
        ).first()
  except Exception as error:
    return _unavailable(company_id, error)
  if period is None or from_date < period.period_start:
    return None
  return await build_report_data_status(session, company_id, period_id=str(period.id), from_date=from_date, to_date=to_date, now=now)


@contextmanager
def _reading(what: str) -> Iterator[None]:
  """Names the read that failed, with the database's own message: the reason goes out in the report's answer."""
  try:
    yield
  except DBAPIError as error:
    raise RuntimeError(f"{what} failed: {pg_error_message(error)}") from error


def _unavailable(company_id: UUID | str, error: Exception) -> dict[str, Any]:
  log.warning("report data status unavailable", companyId=str(company_id), reason=str(error))
  return {"unavailable": True, "reason": str(error)}


async def _build(session: AsyncSession, company_id: UUID | str, period_id: str, from_date: str | None, to_date: str | None, now: datetime) -> dict[str, Any]:
  repository = ReportRepository(session)
  with _reading("fiscal period read"):
    period = await repository.fiscal_period(company_id, period_id)
  if period is None:
    raise LookupError("fiscal period read failed: not found")
  with _reading("company settings read"):
    settings = await repository.company_settings(company_id) or {}
  start, end = from_date or period["period_start"], to_date or period["period_end"]

  unbooked = (await UNBOOKED_BANK_LINES.count(session, company_id, from_date=start, to_date=end))["total"]
  with _reading("draft entry count"):
    drafts = (
      await session.execute(
        text("""
            SELECT count(*) FROM journal_entries WHERE company_id = CAST(:c AS uuid) AND status = 'draft'
            AND entry_date BETWEEN CAST(CAST(:from AS text) AS date) AND CAST(CAST(:to AS text) AS date)
          """),
        {"c": str(company_id), "from": start, "to": end},
      )
    ).scalar_one()
  # Revoked and pending_selection connections never fed the ledger.
  with _reading("bank connection read"):
    connections = await session.execute(
      text("""
          SELECT status, to_jsonb(last_synced_at) #>> '{}' AS last_synced_at FROM bank_connections
          WHERE company_id = CAST(:c AS uuid) AND status IN ('active', 'error', 'expired')
        """),
      {"c": str(company_id)},
    )
  feed_status, last_sync = _bank_feed(connections.mappings().all())
  reconciled_through, has_bank_accounts, adopted = await _bank_reconciliation(session, company_id)

  lock_through = settings.get("bookkeeping_locked_through")
  status, lock_date = "open", None
  if period["is_closed"]:
    status, lock_date = "closed", period["locked_at"]
  elif period["locked_at"]:
    status, lock_date = "locked", period["locked_at"]
  elif lock_through and lock_through >= end:
    status, lock_date = "locked", lock_through
  method = settings.get("accounting_method")
  method = method if method in ("cash", "accrual") else None

  caveats = []
  if status == "open":
    caveats.append(f"Period {period['name']} is open: these figures can still change.")
  if unbooked > 0:
    caveats.append(f"{unbooked} bank transaction(s) dated {start} to {end} have no verifikat yet, so they are not in these figures.")
  if drafts > 0:
    caveats.append(f"{drafts} draft entr{'y' if drafts == 1 else 'ies'} in the range are not posted and not included.")
  if method == "cash":
    # Worded to hold for every report: the income statement leaves year-end entries out while others include them.
    caveats.append(
      "Cash method (kontantmetoden): invoices are booked when paid; unpaid customer and supplier invoices enter the books only"
      + " through the year-end (bokslut) entries."
    )
  stale = _is_feed_stale(feed_status, last_sync, end, now)
  if stale and last_sync:
    caveats.append(
      f"The bank feed has stopped syncing (last synced {last_sync[:10]}): transactions after that date are not imported unless added another way."
      if feed_status == "stopped"
      else f"A bank feed last synced {last_sync[:10]}: its transactions after that date are not imported yet."
    )
  # Only for companies that sign off reconciliations at all: on every answer the caveat would be noise. A current-year report
  # is not measured against a period end in the future.
  if adopted and has_bank_accounts:
    expected_through = min(end, previous_month_end_iso(today_iso_stockholm(now)))
    if reconciled_through is None:
      caveats.append("At least one bank account has no reconciliation sign-off.")
    elif reconciled_through < expected_through:
      caveats.append(f"Bank reconciliation is signed off only through {reconciled_through}.")

  return {
    "computed_at": now.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
    "range": {"from": start, "to": end},
    "period": {"period_id": str(period["id"]), "name": period["name"], "status": status, "lock_date": lock_date[:10] if lock_date else None},
    "accounting_method": method,
    "unbooked_transactions": unbooked,
    "draft_entries": drafts,
    "bank": {"feed_status": feed_status, "last_sync_at": last_sync, "stale": stale, "reconciled_through": reconciled_through},
    "preliminary": status == "open" or unbooked > 0 or drafts > 0,
    "caveats": caveats,
  }


def _bank_feed(rows: Sequence[Mapping[str, Any]]) -> tuple[str | None, str | None]:
  """(feed_status, last_sync_at). With an active connection the stalest active one decides: it is what leaves rows out. With
  none, an error or expired connection is a feed that stopped, and its newest sync is where the data ends."""

  def sync_times(group: Sequence[Mapping[str, Any]]) -> list[str]:
    return sorted((r["last_synced_at"] for r in group if r["last_synced_at"]), key=datetime.fromisoformat)

  active = [r for r in rows if r["status"] == "active"]
  if active:
    return "active", next(iter(sync_times(active)), None)
  if rows:
    return "stopped", next(reversed(sync_times(rows)), None)
  return None, None


def _is_feed_stale(feed_status: str | None, last_sync: str | None, to_date: str, now: datetime) -> bool:
  """Only when the range reaches past the last sync: from there a stopped feed is stale, an active one once older than
  STALE_SYNC. A feed that never synced has no date to measure from."""
  if not last_sync or to_date < last_sync[:10]:
    return False
  return feed_status == "stopped" or now - datetime.fromisoformat(last_sync) > STALE_SYNC


async def _bank_reconciliation(session: AsyncSession, company_id: UUID | str) -> tuple[str | None, bool, bool]:
  """(reconciled_through, has_bank_accounts, adopted): the earliest active sign-off across the live accounts, reconnect duplicates
  counted once, None when any is unsigned; and whether the company has a sign-off on any account."""
  with _reading("cash account read"):
    found = await session.execute(
      text("""
          SELECT id::text AS id, iban, currency, ledger_account, is_primary, created_at FROM cash_accounts
          WHERE company_id = CAST(:c AS uuid) AND enabled = true
        """),
      {"c": str(company_id)},
    )
  accounts = [dict(row) for row in found.mappings()]
  signoffs = await RECONCILIATION_SIGNOFFS.latest(session, company_id)
  adopted = len(signoffs) > 0
  if not accounts:
    return None, False, adopted
  twins = await superseded_twins(session, company_id, accounts)
  through = [(signoffs.get(RECONCILIATION_SIGNOFFS.bank_account_key(a["id"])) or {}).get("through_date") for a in accounts if a["id"] not in twins]
  return (min(through) if through and all(through) else None), True, adopted
