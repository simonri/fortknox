"""The ingående balanser a year's SIE file stated, for a year whose import did not book them (port of
src/lib/import/opening-balance/sie-file.ts).

A continuation import (the company already had activity before the year) skips the file's #IB: the year's IB follows the prior
year's lines instead. The file's statement survives only in the import's sealed manifest (effectiveOpeningBalances, the globally
resolved IB set), in source account numbers. When the prior year is later undone, that statement is what the year's IB is booked
from (crm#1099)."""

from collections.abc import Mapping
from decimal import Decimal
from typing import Any, TypedDict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.period_service import resolve_previous_fiscal_period
from api.money import round_ore
from api.sie.continuity import file_opening_balance_by_account, stored_opening_balances

_ZERO = Decimal(0)


class SIEFileOpeningBalance(TypedDict):
  import_id: str
  filename: str
  lines: list[dict[str, Any]]
  """{account_number, debit_amount, credit_amount}."""
  total_debit: Decimal
  total_credit: Decimal


def to_sie_file_opening_balance(row: Mapping[str, Any]) -> SIEFileOpeningBalance | None:
  """toSIEFileOpeningBalance: an import's stored balances through its own approved mappings, the way buildSplitOpeningLines
  does: an account without a target is skipped, several source accounts on one target are summed."""
  manifest = row["manifest"] or {}
  mappings = (manifest.get("input") or {}).get("mappings")
  stored = stored_opening_balances(manifest.get("effectiveOpeningBalances"))
  by_account = file_opening_balance_by_account(stored, mappings if isinstance(mappings, list) else [])
  lines = [
    {"account_number": account, "debit_amount": max(amount, _ZERO), "credit_amount": max(-amount, _ZERO)}
    for account, amount in sorted(by_account.items())
    if amount != 0
  ]
  if not lines:
    return None
  return {
    "import_id": str(row["id"]),
    "filename": row["filename"] or "",
    "lines": lines,
    "total_debit": round_ore(sum(line["debit_amount"] for line in lines)),
    "total_credit": round_ore(sum(line["credit_amount"] for line in lines)),
  }


async def previous_year_has_bookkeeping(session: AsyncSession, company_id: UUID | str, period_start: str) -> bool:
  """previousYearHasBookkeeping: whether the year just before `period_start` holds live bokföring again: a posted verifikat in it
  that is not a storno (an undone import leaves only reversed originals and their stornos).

  The review that offers the file's IB is raised when that year's import is undone, and a later import of the same year leaves it
  open when this year has no IB verifikat. The year then opens on the year before's utgående balanser again, as a continuation
  import leaves it, so booking the file's #IB on top would open it on other balances than the year before closed on (ÅRL 2 kap.
  kontinuitet; PH 193)."""
  previous = await resolve_previous_fiscal_period(session, company_id, {"period_start": period_start})
  if previous is None:
    return False
  found = await session.execute(
    text("SELECT 1 FROM journal_entries WHERE company_id = :c AND fiscal_period_id = :p AND status = 'posted' AND source_type <> 'storno' LIMIT 1"),
    {"c": str(company_id), "p": previous["id"]},
  )
  return found.first() is not None


async def read_sie_file_opening_balance(session: AsyncSession, company_id: UUID | str, fiscal_period_id: str) -> SIEFileOpeningBalance | None:
  """readSIEFileOpeningBalance: the latest completed import of the year, read for its stored IB."""
  latest = await session.execute(
    text("""
      SELECT id, filename, manifest FROM sie_imports
       WHERE company_id = :c AND fiscal_period_id = CAST(CAST(:p AS text) AS uuid) AND job_kind = 'import' AND job_state = 'completed'
       ORDER BY created_at DESC LIMIT 1
    """),
    {"c": str(company_id), "p": str(fiscal_period_id)},
  )
  row = latest.mappings().first()
  return to_sie_file_opening_balance(row) if row else None
