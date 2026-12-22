"""End of the company's SIE-migration data coverage, and the open bank rows it may explain (port of
src/lib/transactions/migration-coverage.ts).

The latest entry_date among posted imported verifikat is the outer bound of the quiet "från perioden före din
migrering" marker on inbox rows: only a row dated on or before it can carry the marker, and only when the ledger also
explains it (fetch_open_pre_migration_rows, crm#1239).

Derived from journal_entries, NOT from sie_imports.fiscal_year_end: a SIE file exported mid-year still declares the
full fiscal year in #RAR 0, so for a mid-year migrator fiscal_year_end is a FUTURE date and every new bank transaction
satisfied `date <= cutoff` until New Year (the 2026-08-30 user report). The imported vouchers themselves end where the
old system's data ends, which is the boundary the marker is about.

Armed only when an SIE import is in place: source_type='import' is accepted from API clients too
(CreateJournalEntrySchema), so without the gate a third-party backfill labeled 'import' would paint a false
pre-migration marker across a company that never migrated.

The importer's omföringsverifikation (skipped-voucher adjustment) is excluded by its hardcoded description prefix: it
is deliberately dated at fiscal year end (sie-import.ts) and would reintroduce the future-date bug for any import with
skipped vouchers. Excluding by description rather than by its 'M' voucher series keeps genuine series-M vouchers from
the source file in the max. Accepted residuals (the TS's): bank movement covered only by the omföring falls outside the
cutoff, and an inline rättelse renaming the omföring re-admits its fiscal-year-end date for that one company.

Undo/replace of an import deletes or recreates these entries, so the cutoff self-corrects with no stored state.
"""

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message, pg_row
from api.common.db_error import db_error
from api.transactions.booking_duplicate import is_bank_range_account

# whereSieImportInPlace (src/lib/bookkeeping/sie-import-in-place.ts): job_state is the durable job's state machine and
# status the column from before it, which stays 'completed' while an import is being undone and which a stopped
# duplicate repair writes too. An import is in place when both agree.
SIE_IMPORT_IN_PLACE_SQL = "status = 'completed' AND (job_state IS NULL OR (job_state = 'completed' AND job_kind = 'import'))"

# The importer's description prefix (PostgREST `.not('description', 'like', ...)`: NOT (description LIKE ...), which
# also leaves out a NULL description, as the TS query did).
OMFORING_DESCRIPTION_LIKE = "Omföringsverifikation:%"


async def fetch_migration_coverage_end(session: AsyncSession, company_id: UUID | str) -> str | None:
  """fetchMigrationCoverageEnd: the latest entry_date (YYYY-MM-DD) of the company's posted imported verifikat, None
  when the company has no completed migration or no such entry (callers render no marker). A failed read answers
  None, as the TS ignored the query's error."""
  params = {"c": str(company_id), "omforing": OMFORING_DESCRIPTION_LIKE}
  try:
    async with session.begin_nested():
      completed = (
        await session.execute(text(f"SELECT id FROM sie_imports WHERE company_id = CAST(:c AS uuid) AND {SIE_IMPORT_IN_PLACE_SQL} LIMIT 1"), params)
      ).first()
  except DBAPIError:
    return None
  if completed is None:
    return None

  try:
    async with session.begin_nested():
      entry_date = (
        await session.execute(
          text("""
            SELECT entry_date FROM journal_entries
             WHERE company_id = CAST(:c AS uuid) AND status = 'posted' AND source_type = 'import' AND NOT (description LIKE :omforing)
             ORDER BY entry_date DESC LIMIT 1
          """),
          params,
        )
      ).scalar()
  except DBAPIError:
    return None
  return entry_date.isoformat() if entry_date is not None else None


@dataclass(slots=True)
class PreMigrationRowGroup:
  """The open pre-migration rows of one cash account and the ledger scope to search for them."""

  # The ledger account the detector scans: None scans the whole bank range (1910-1949).
  scan_account: str | None
  # {id, date, amount, currency, amount_sek, exchange_rate}: what detect_explaining_voucher_sets reads.
  rows: list[dict[str, Any]] = field(default_factory=list)


def pre_migration_scan_account(ledger_account: str | None) -> str | None:
  """preMigrationScanAccount: the ledger scope that can explain a row settling on `ledger_account`.

  A bank account (1910-1949) widens to the whole bank range: the cash account's ledger mapping is set up here, after
  the old system booked, so the movement may sit on another bank account (1930 against 1940), and the marker's claim
  holds on any of them. Any other settlement account (a 1686 payment provider, a 2890 card) stays exactly itself, like
  the booking doors: a 1930 voucher never explains a card row."""
  account = (ledger_account or "").strip()
  return None if not account or is_bank_range_account(account) else account


async def fetch_open_pre_migration_rows(session: AsyncSession, company_id: UUID | str, coverage_end: str) -> list[PreMigrationRowGroup]:
  """fetchOpenPreMigrationRows: the open inbox rows dated on or before the migration coverage end, grouped per cash
  account with the ledger scope to search (crm#1239).

  The marker used to be date-only, and one late imported voucher stretched the window over weeks the old system never
  booked. The caller asks the ledger per row instead and marks only the rows it explains. One group per cash account
  (rows without one form their own): the detector lets a voucher explain one row per call, so separate calls keep an
  own-account transfer explaining both of its rows. A failed read raises: a row's scope would be a guess."""
  params = {"c": str(company_id), "end": coverage_end}
  try:
    async with session.begin_nested():
      rows = (
        (
          await session.execute(
            text("""
              SELECT id, date, amount, currency, amount_sek, exchange_rate, cash_account_id FROM open_bank_rows
               WHERE company_id = CAST(:c AS uuid) AND is_business IS NULL AND date <= CAST(CAST(:end AS text) AS date)
               ORDER BY date ASC, id ASC
            """),
            params,
          )
        )
        .mappings()
        .all()
      )
  except DBAPIError as e:
    raise db_error(e, None) from e

  ledger_by_cash_account: dict[Any, str | None] = {}
  if any(row["cash_account_id"] for row in rows):
    try:
      async with session.begin_nested():
        accounts = await session.execute(text("SELECT id, ledger_account FROM cash_accounts WHERE company_id = CAST(:c AS uuid)"), {"c": str(company_id)})
        ledger_by_cash_account = {account.id: account.ledger_account for account in accounts}
    except DBAPIError as e:
      raise RuntimeError(f"migration coverage: cash account lookup failed: {pg_error_message(e)}") from e

  groups: dict[Any, PreMigrationRowGroup] = {}
  for row in rows:
    cash_account_id = row["cash_account_id"]
    if cash_account_id not in groups:
      groups[cash_account_id] = PreMigrationRowGroup(scan_account=pre_migration_scan_account(ledger_by_cash_account.get(cash_account_id)))
    groups[cash_account_id].rows.append({key: value for key, value in pg_row(row).items() if key != "cash_account_id"})
  return list(groups.values())
