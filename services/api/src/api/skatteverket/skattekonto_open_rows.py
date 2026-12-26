"""Which skattekonto rows are open work (src/lib/skatteverket/skattekonto-open-rows.ts), the one definition behind Att göra, the Hem
step, the inbox, the skattekonto page and the reconciliation's before_history list.

A row is open work when Skatteverket has carried it out (status 'booked'), no verifikat holds it, the user has not ignored it, and it is
dated on or after the latest ingående balans on the skattekonto account. The IB restates everything before it: booking an older row
would put it on the account a second time. Such a row is listed apart, outside every sum and count, and may still be linked or ignored
(crm#1153, crm#2010)."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.ledger_balance import find_opening_balance_floor
from api.common.dates import today_iso_stockholm


SKATTEKONTO_ROW_OPEN = """
  status = 'booked' AND journal_entry_id IS NULL AND is_ignored = false
  AND (CAST(:opening_date AS text) IS NULL OR transaktionsdatum >= CAST(CAST(:opening_date AS text) AS date))
"""
"""is_open_skattekonto_row as a condition on a query of skattekonto_transactions; bind opening_date, None without an IB."""


def _settled_and_unhandled(row: Mapping[str, Any]) -> bool:
  return row["status"] == "booked" and not row.get("journal_entry_id") and not row.get("is_ignored")


def _carried_by_opening_balance(row: Mapping[str, Any], opening_date: str | None) -> bool:
  return opening_date is not None and row["transaktionsdatum"] < opening_date


def is_open_skattekonto_row(row: Mapping[str, Any], opening_date: str | None) -> bool:
  return _settled_and_unhandled(row) and not _carried_by_opening_balance(row, opening_date)


def is_skattekonto_row_before_history(row: Mapping[str, Any], opening_date: str | None) -> bool:
  """Open work but for its date: carried by the IB."""
  return _settled_and_unhandled(row) and _carried_by_opening_balance(row, opening_date)


async def read_skattekonto_opening_date(session: AsyncSession, company_id: UUID | str, *, account: str | None = None, through: str | None = None) -> str | None:
  """The date of the latest ingående balans on the skattekonto account through `through` (today in Sweden), None when it has none.
  Raises when it cannot be read; a caller that then takes None shows every row as work, the safe side."""
  from api.skatteverket.service import resolve_skattekonto_account

  account = account or await resolve_skattekonto_account(session, company_id)
  floor = await find_opening_balance_floor(session, company_id, account, through or today_iso_stockholm())
  return floor.date if floor else None
