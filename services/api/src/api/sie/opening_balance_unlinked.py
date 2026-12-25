"""A year's posted ingående balans the period does not point at (port of src/lib/import/opening-balance/unlinked.ts;
ported ahead by reports.api.01 for the trial balance, import_export.api.19 closes the file)."""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.entry_lines import fetch_entry_lines


@dataclass(frozen=True, slots=True)
class UnlinkedOpeningBalance:
  entry_id: str
  lines: list[dict[str, Any]]
  """{account_number, debit_amount, credit_amount, dimensions}."""


async def find_unlinked_opening_balance(session: AsyncSession, company_id: UUID | str, period_start: str) -> UnlinkedOpeningBalance | None:
  """findUnlinkedOpeningBalance: the IB verifikat of the year starting on `period_start` when the period has no
  opening_balance_entry_id: posted, source_type 'opening_balance' and dated on the year's first day, the definition the
  derived IB uses (20261025120000).

  None unless the reading is unambiguous: exactly one such verifikat, with balance-sheet lines only (class 1-2). With
  several, or with a result line that leaving the verifikat out of the period would drop from the resultaträkning, the year
  reads as before."""
  from api.invoices.build_invoice_write import is_balance_sheet_account

  lines = await fetch_entry_lines(
    session,
    line_columns="id, journal_entry_id, account_number, debit_amount, credit_amount, dimensions",
    filter_entries=lambda q: (
      q.eq("company_id", str(company_id)).eq("source_type", "opening_balance").eq("status", "posted").eq("entry_date", str(period_start))
    ),
    attach_entries_as=None,
  )
  if not lines or len({line["journal_entry_id"] for line in lines}) > 1:
    return None
  if not all(is_balance_sheet_account(line["account_number"]) for line in lines):
    return None
  return UnlinkedOpeningBalance(str(lines[0]["journal_entry_id"]), lines)
