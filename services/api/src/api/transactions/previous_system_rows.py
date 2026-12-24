"""Bank rows the previous system already booked (port of src/lib/transactions/previous-system-rows.ts, crm#1954).

The case: a company moves here with SIE files, and the bank connection then fetches history back past the day the old
books end. The relink after the import pairs a row with an imported verifikat when one bank line has its amount. A row
the old system booked split (one payment for several supplier invoices, a card settlement, the month's bank fees as
several verifikat) has no such line, so it stays among the rows to book although its money is in the imported books.
Booking it again books it twice.

The cut-off is fetch_migration_coverage_end. No completed import, no cut-off, and nothing here applies.

The rows: open work (open_bank_rows: no live verifikat, not ignored, not private), never triaged, dated on or before
the cut-off, and linked to nothing: no pointer (a stale one goes to the one-row door, which logs the unlink), no
customer or supplier invoice, no pinned underlag or receipt, no voucher link or payment row of any kind, and no
proposed match to a verifikat (linking it is the better answer, and the review list holds those rows).

Marking them is the ignore flag the one-row door sets (api.transactions.ignore): no verifikat, nothing deleted, a
locked period does not block it, and each row comes back one by one under Alla, Ignorerade. No suggestion_log decision
is written per row: the old system's booking is no verdict on what the row was offered.
"""

from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db_error import db_error
from api.transactions.migration_coverage import fetch_migration_coverage_end

# Rows per UPDATE.
ID_CHUNK = 100

# The tables that link a bank row to something besides its own columns. A link that books the row already keeps it out
# of open_bank_rows; these reads catch the rest (a supplementary voucher link, a payment row whose verifikat is gone).
LINK_TABLES = ("transaction_voucher_links", "invoice_payments", "supplier_invoice_payments")

# The selection on a row's own columns, the same on the read and on the write: a row categorized, linked or given a
# proposed match between the two is not written.
_ON_OR_BEFORE_CUTOFF_AND_UNLINKED = """
  company_id = CAST(:c AS uuid) AND is_business IS NULL AND date <= CAST(CAST(:cutoff AS text) AS date)
  AND journal_entry_id IS NULL AND invoice_id IS NULL AND supplier_invoice_id IS NULL AND document_id IS NULL
  AND receipt_id IS NULL AND potential_journal_entry_id IS NULL
"""


@dataclass(frozen=True, slots=True)
class PreviousSystemRows:
  # The last day the imported books cover; None without a completed SIE import.
  cutoff: str | None
  # The rows to mark, oldest first.
  ids: list[str] = field(default_factory=list)
  first_date: str | None = None
  last_date: str | None = None


@dataclass(frozen=True, slots=True)
class PreviousSystemRowsMarked:
  cutoff: str
  transaction_ids: list[str]
  ok: Literal[True] = True


@dataclass(frozen=True, slots=True)
class PreviousSystemRowsRefused:
  # no_import: no completed SIE import any more. cutoff_changed: the imported books now end another day.
  reason: Literal["no_import", "cutoff_changed"]
  cutoff: str | None
  ok: Literal[False] = False


type MarkPreviousSystemRowsOutcome = PreviousSystemRowsMarked | PreviousSystemRowsRefused


async def _execute(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[Any]:
  try:
    async with session.begin_nested():
      return list((await session.execute(text(sql), params)).all())
  except DBAPIError as e:
    raise db_error(e, None) from e


async def _linked_ids(session: AsyncSession, company_id: UUID | str, ids: list[str]) -> set[str]:
  """The ids among `ids` that any link table names. Raises on a failed read: the selection would be a guess."""
  linked: set[str] = set()
  for table in LINK_TABLES:
    rows = await _execute(
      session,
      f"SELECT transaction_id FROM {table} WHERE company_id = CAST(:c AS uuid) AND transaction_id = ANY(CAST(:ids AS uuid[]))",
      {"c": str(company_id), "ids": ids},
    )
    linked.update(str(row.transaction_id) for row in rows)
  return linked


async def find_previous_system_rows(session: AsyncSession, company_id: UUID | str) -> PreviousSystemRows:
  """findPreviousSystemRows: the cut-off and the rows on or before it that the previous system booked. Read only;
  raises on a failed read."""
  cutoff = await fetch_migration_coverage_end(session, company_id)
  if not cutoff:
    return PreviousSystemRows(cutoff=None)
  rows = await _execute(
    session,
    f"SELECT id, date FROM open_bank_rows WHERE {_ON_OR_BEFORE_CUTOFF_AND_UNLINKED} ORDER BY date ASC, id ASC",
    {"c": str(company_id), "cutoff": cutoff},
  )
  if rows:
    linked = await _linked_ids(session, company_id, [str(row.id) for row in rows])
    rows = [row for row in rows if str(row.id) not in linked]
  if not rows:
    return PreviousSystemRows(cutoff=cutoff)
  return PreviousSystemRows(cutoff=cutoff, ids=[str(row.id) for row in rows], first_date=rows[0].date.isoformat(), last_date=rows[-1].date.isoformat())


async def mark_previous_system_rows(session: AsyncSession, company_id: UUID | str, seen_cutoff: str) -> MarkPreviousSystemRowsOutcome:
  """markPreviousSystemRows: set the ignore flag on every row the selection holds now, as long as the cut-off is still
  the one the person saw. An import undone or replaced since moves the cut-off, and then nothing is written. Raises on
  a database failure."""
  found = await find_previous_system_rows(session, company_id)
  if not found.cutoff:
    return PreviousSystemRowsRefused(reason="no_import", cutoff=None)
  if found.cutoff != seen_cutoff:
    return PreviousSystemRowsRefused(reason="cutoff_changed", cutoff=found.cutoff)

  written: set[str] = set()
  for start in range(0, len(found.ids), ID_CHUNK):
    rows = await _execute(
      session,
      f"""UPDATE transactions SET is_ignored = true
           WHERE {_ON_OR_BEFORE_CUTOFF_AND_UNLINKED} AND id = ANY(CAST(:ids AS uuid[])) AND is_ignored = false
          RETURNING id""",
      {"c": str(company_id), "cutoff": found.cutoff, "ids": found.ids[start : start + ID_CHUNK]},
    )
    written.update(str(row.id) for row in rows)
  return PreviousSystemRowsMarked(cutoff=found.cutoff, transaction_ids=[i for i in found.ids if i in written])
