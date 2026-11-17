"""Ledger balances of one account (port of src/lib/reconciliation/gl-balance.ts, ported early by
reconciliation.api.01): the trial balance's posted + reversed predicate, and the opening-balance floor (the latest IB
on the account that sits on a fiscal-year start)."""

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.money import round_ore, to_double
from api.reconciliation import db

log = create_logger("reconciliation/gl-balance")

LEDGER_BALANCE_STATUSES = ("posted", "reversed")


@dataclass(frozen=True, slots=True)
class OpeningBalanceFloor:
  date: str
  amount: Decimal
  entry_ids: list[str]


def _or_zero_double(value: Any) -> float:
  """`Number(x || 0)` on a numeric column: the double the TS summed."""
  return to_double(db.num(value))


def net_debit_minus_credit(rows: Iterable[Mapping[str, Any]]) -> Decimal:
  """`sum += Number(debit || 0) - Number(credit || 0)` over the rows in order, then roundOre: in doubles, as the TS
  sums (gl-balance.ts). The line amounts are unbounded numeric, so an exact Decimal sum of sub-öre lines can round to
  another öre; pinned by tests/parity/reconciliation/gl_balance.expected.json.gz."""
  total = 0.0
  for r in rows:
    total += _or_zero_double(r.get("debit_amount")) - _or_zero_double(r.get("credit_amount"))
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
  < before), öre-rounded; None when the read fails."""
  where = ["je.company_id = CAST(:c AS uuid)", "je.status IN ('posted', 'reversed')", "l.account_number = :acct"]
  params: dict[str, Any] = {"c": str(company_id), "acct": account_number}
  if cutoff_date:
    where.append("je.entry_date <= CAST(:cutoff AS date)")
    params["cutoff"] = date.fromisoformat(cutoff_date)
  if from_date:
    where.append("je.entry_date >= CAST(:fromd AS date)")
    params["fromd"] = date.fromisoformat(from_date)
  if before_date:
    where.append("je.entry_date < CAST(:before AS date)")
    params["before"] = date.fromisoformat(before_date)

  async def run() -> list[dict[str, Any]] | None:
    return await db.rows(
      session,
      f"""
      SELECT l.debit_amount, l.credit_amount FROM journal_entry_lines l JOIN journal_entries je ON je.id = l.journal_entry_id
       WHERE {" AND ".join(where)} ORDER BY l.id
      """,
      params,
    )

  found = await db.guarded(session, run, None)
  if found is None:
    log.warn(
      "sumAccountBalance failed",
      {"companyId": str(company_id), "accountNumber": account_number, "options": {"cutoffDate": cutoff_date, "fromDate": from_date, "beforeDate": before_date}},
    )
    return None
  return net_debit_minus_credit(found)


async def find_opening_balance_floor(session: AsyncSession, company_id: Any, account_number: str, cutoff_date: str) -> OpeningBalanceFloor | None:
  """findOpeningBalanceFloor: the latest posted opening_balance verifikat on the account dated on a fiscal-year start
  (<= cutoff), its net amount on the account and the entry ids of that date; None without one. A failed read
  raises."""
  lines = await db.rows(
    session,
    """
    SELECT l.debit_amount, l.credit_amount, je.id AS entry_id, je.entry_date
      FROM journal_entry_lines l JOIN journal_entries je ON je.id = l.journal_entry_id
     WHERE je.company_id = CAST(:c AS uuid) AND je.status = 'posted' AND je.source_type = 'opening_balance'
       AND je.entry_date <= CAST(:cutoff AS date) AND l.account_number = :acct
     ORDER BY l.id
    """,
    {"c": str(company_id), "cutoff": date.fromisoformat(cutoff_date), "acct": account_number},
  )
  if not lines:
    return None
  starts = await db.rows(
    session,
    "SELECT period_start FROM fiscal_periods WHERE company_id = CAST(:c AS uuid) AND period_start = ANY(CAST(:dates AS date[]))",
    {"c": str(company_id), "dates": sorted({date.fromisoformat(line["entry_date"]) for line in lines})},
  )
  year_starts = {r["period_start"] for r in starts}
  return opening_balance_floor_of(lines, year_starts)


def opening_balance_floor_of(lines: Sequence[Mapping[str, Any]], year_starts: Collection[str]) -> OpeningBalanceFloor | None:
  """findOpeningBalanceFloor's pick over what it read: the IB lines (line id order, entry_id and entry_date on each)
  dated on a fiscal-year start, the latest such date, the öre-rounded net of its lines and their entry ids."""
  ib = [line for line in lines if line["entry_date"] in year_starts]
  if not ib:
    return None
  latest = max(line["entry_date"] for line in ib)
  same_day = [line for line in ib if line["entry_date"] == latest]
  entry_ids: list[str] = []
  for line in same_day:
    if line["entry_id"] not in entry_ids:
      entry_ids.append(line["entry_id"])
  return OpeningBalanceFloor(date=latest, amount=net_debit_minus_credit(same_day), entry_ids=entry_ids)
