"""Ledger balances of one account (port of src/lib/reconciliation/gl-balance.ts, ported early by
reconciliation.api.01): the trial balance's posted + reversed predicate, and the opening-balance floor (the latest IB
on the account that sits on a fiscal-year start)."""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.logger import create_logger
from api.money import round_ore
from api.reconciliation import db

log = create_logger("reconciliation/gl-balance")

LEDGER_BALANCE_STATUSES = ("posted", "reversed")


@dataclass(frozen=True, slots=True)
class OpeningBalanceFloor:
  date: str
  amount: Decimal
  entry_ids: list[str]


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
      f"SELECT l.debit_amount, l.credit_amount FROM journal_entry_lines l JOIN journal_entries je ON je.id = l.journal_entry_id WHERE {' AND '.join(where)}",
      params,
    )

  found = await db.guarded(session, run, None)
  if found is None:
    log.warn(
      "sumAccountBalance failed",
      {"companyId": str(company_id), "accountNumber": account_number, "options": {"cutoffDate": cutoff_date, "fromDate": from_date, "beforeDate": before_date}},
    )
    return None
  total = sum((db.num(r.get("debit_amount")) - db.num(r.get("credit_amount")) for r in found), Decimal(0))
  return round_ore(total)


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
  ib = [line for line in lines if line["entry_date"] in year_starts]
  if not ib:
    return None
  latest = max(line["entry_date"] for line in ib)
  amount = Decimal(0)
  entry_ids: list[str] = []
  for line in ib:
    if line["entry_date"] != latest:
      continue
    amount += db.num(line.get("debit_amount")) - db.num(line.get("credit_amount"))
    if line["entry_id"] not in entry_ids:
      entry_ids.append(line["entry_id"])
  return OpeningBalanceFloor(date=latest, amount=round_ore(amount), entry_ids=entry_ids)
