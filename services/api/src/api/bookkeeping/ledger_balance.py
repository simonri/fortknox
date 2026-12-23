"""The balance reads of the ledger (port of src/lib/bookkeeping/ledger-balance.ts, ported ahead by
reconciliation.delta.04 when gl-balance.ts became its re-export; bookkeeping.api.14 owns it): one account's debit less
credit under the trial balance's posted + reversed predicate, and the opening-balance floor."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.bookkeeping.rows import pg_error_message
from api.common.account_ib_floor import account_ib_floor
from api.common.logger import create_logger
from api.money import round_ore, to_double

log = create_logger("reconciliation/gl-balance")

LEDGER_BALANCE_STATUSES = ("posted", "reversed")
"""Storno keeps the original in the books as 'reversed' and posts a separate reversal, so a balance counts both:
'posted' alone would cancel the movement twice."""


@dataclass(frozen=True, slots=True)
class OpeningBalanceFloor:
  date: str
  """The first day of the fiscal year the IB opens."""
  amount: Decimal
  """Net debit less credit of the IB lines on the account."""
  entry_ids: list[str]
  """The IB verifikat: normally one, same-date duplicates are all counted."""


def net_debit_minus_credit(rows: Iterable[Mapping[str, Any]]) -> Decimal:
  """`sum += Number(debit || 0) - Number(credit || 0)` over the rows in order, then roundOre: in doubles, as the TS
  sums. The line amounts are unbounded numeric, so an exact Decimal sum of sub-öre lines can round to another öre;
  pinned by tests/parity/reconciliation/gl_balance.expected.json.gz."""
  total = 0.0
  for r in rows:
    total += to_double(r["debit_amount"] or 0) - to_double(r["credit_amount"] or 0)
  return round_ore(total)


async def sum_account_balance(
  session: AsyncSession,
  company_id: Any,
  account_number: str,
  *,
  cutoff_date: str | None = None,
  from_date: str | None = None,
  before_date: str | None = None,
) -> Decimal | None:
  """sumAccountBalance: debit - credit on the account over posted + reversed verifikat (entry_date <= cutoff, >= from,
  < before), öre-rounded. None, never 0, when the read fails: 0 is a balance claim."""
  where = ["je.company_id = :company_id", "je.status = ANY(:statuses)", "l.account_number = :account_number"]
  params: dict[str, Any] = {"company_id": UUID(str(company_id)), "statuses": list(LEDGER_BALANCE_STATUSES), "account_number": account_number}
  for operator, name, day in (("<=", "cutoff_date", cutoff_date), (">=", "from_date", from_date), ("<", "before_date", before_date)):
    if day:
      where.append(f"je.entry_date {operator} :{name}")
      params[name] = date.fromisoformat(day)
  try:
    async with session.begin_nested():
      found = await session.execute(
        text(f"""
          SELECT l.debit_amount, l.credit_amount FROM journal_entry_lines l JOIN journal_entries je ON je.id = l.journal_entry_id
           WHERE {" AND ".join(where)} ORDER BY l.id
        """),
        params,
      )
  except DBAPIError as err:
    log.warn(
      "sumAccountBalance failed",
      {
        "companyId": str(company_id),
        "accountNumber": account_number,
        "options": {"cutoffDate": cutoff_date, "fromDate": from_date, "beforeDate": before_date},
        "error": pg_error_message(err),
      },
    )
    return None
  return net_debit_minus_credit(found.mappings())


async def find_opening_balance_floor(session: AsyncSession, company_id: Any, account_number: str, cutoff_date: str) -> OpeningBalanceFloor | None:
  """findOpeningBalanceFloor: the latest ingående balans on the account dated on or before cutoff_date
  (api.common.account_ib_floor, where the rule lives). An IB restates everything booked before it, so a balance that
  sums across one counts those years twice (issue #751).

  None when the account has no IB. Raises on a read failure: the floor decides what the balance is, so a caller must
  not guess it."""
  try:
    async with session.begin_nested():
      floor = await account_ib_floor(session, UUID(str(company_id)), account_number, date.fromisoformat(cutoff_date))
  except DBAPIError as err:
    raise RuntimeError(f"Kunde inte läsa ingående balans: {pg_error_message(err)}") from err
  if floor is None:
    return None
  return OpeningBalanceFloor(date=floor.floor_date.isoformat(), amount=floor.amount, entry_ids=[str(entry_id) for entry_id in floor.entry_ids])
