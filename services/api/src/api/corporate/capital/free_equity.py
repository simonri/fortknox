"""The beloppsspärr for a dividend (ABL 17:3 first paragraph, 17:4; port of src/lib/bolaget/capital/free-equity.ts): the fritt
eget kapital on the last balance sheet before the decision, less the value transfers decided since that balance date (other
dividends, and fondemissions taken from fritt eget kapital), compared with the dividend through the same function the
årsredovisning's AR-DIVIDEND-EXCEEDS-EQUITY check uses (api.annual_report.dividend_equity).

The fritt eget kapital is read from the statutory balance sheet mapping the årsredovisning itself uses
(map_trial_balances_to_k2: överkursfond, balanserat resultat and årets resultat), so a dividend and the annual report never
disagree on the figure.

What it cannot know it says: no earlier fiscal year in the books, or an empty one, answers 'unavailable' (the caller warns, it
does not block); a balance sheet without a recorded årsstämma date answers adopted_on None (the caller warns that the balance
sheet must be adopted, 17:3)."""

from decimal import Decimal
from typing import Literal, TypedDict
from uuid import UUID

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from api.annual_report.dividend_equity import dividend_exceeds_free_equity
from api.annual_report.ixbrl.k2_mapper import map_trial_balances_to_k2
from api.annual_report.trial_balance import TrialBalancePair
from api.corporate.capital import repository
from api.money import Number, round_ore, sum_ore
from api.reports import trial_balance


class FreeEquityCheck(TypedDict):
  basis: Literal["balance_sheet", "unavailable"]
  fiscal_period_id: str | None
  balance_date: str | None
  # The årsstämma date recorded for that year's årsredovisning, if any.
  adopted_on: str | None
  # Fritt eget kapital on the balance sheet.
  free_equity: Decimal | None
  # Dividends and fondemissions from fritt eget kapital decided after the balance date.
  later_transfers: Decimal
  # What is left for this dividend.
  available: Decimal | None
  amount: Decimal
  exceeds: bool


async def free_equity_on_balance_sheet(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> Decimal | None:
  """Fritt eget kapital on the balance sheet of a fiscal year, or None when the year holds no bookkeeping."""
  full = await trial_balance.generate_trial_balance(session, company_id, fiscal_period_id, closing_entry="include")
  pre_closing = await trial_balance.generate_trial_balance(session, company_id, fiscal_period_id, closing_entry="exclude-final")
  if not full["rows"] and not pre_closing["rows"]:
    return None
  mapping = map_trial_balances_to_k2(TrialBalancePair(full["rows"], pre_closing["rows"]), None, legal_form="aktiebolag")
  return round_ore(mapping.totals.fritt_eget_kapital.current)


async def _adopted_on(session: AsyncSession, company_id: UUID, fiscal_period_id: str) -> str | None:
  try:
    async with session.begin_nested():
      day = await repository.agm_date(session, company_id, fiscal_period_id)
  except DBAPIError:
    return None
  return day.isoformat() if day else None


async def _later_transfers(session: AsyncSession, company_id: UUID, balance_date: str, exclude_dividend_id: str | None) -> Decimal:
  dividends = await repository.dividends_after(session, company_id, balance_date, exclude_dividend_id)
  return sum_ore([*dividends, *await repository.free_fund_issues_after(session, company_id, balance_date)])


async def check_free_equity(
  session: AsyncSession, company_id: UUID, decided_on: str, amount: Number, *, exclude_dividend_id: str | None = None
) -> FreeEquityCheck:
  period = await repository.last_period_before(session, company_id, decided_on)
  check: FreeEquityCheck = {
    "basis": "unavailable",
    "fiscal_period_id": None,
    "balance_date": None,
    "adopted_on": None,
    "free_equity": None,
    "later_transfers": Decimal(0),
    "available": None,
    "amount": round_ore(amount),
    "exceeds": False,
  }
  if period is None:
    return check
  period_id, balance_date = period
  check.update(fiscal_period_id=period_id, balance_date=balance_date, adopted_on=await _adopted_on(session, company_id, period_id))
  free = await free_equity_on_balance_sheet(session, company_id, period_id)
  if free is None:
    return check
  later = await _later_transfers(session, company_id, balance_date, exclude_dividend_id)
  available = round_ore(free - later)
  check.update(basis="balance_sheet", free_equity=free, later_transfers=later, available=available)
  check["exceeds"] = dividend_exceeds_free_equity(amount, available)
  return check
