"""Last year's actuals as next year's budget (port of src/lib/budgets/copy.ts).

Each account's booked amount moves to the budget month with the same calendar month, so a season stays a season when the two
years differ in length. Every month of the budget year is answered for an account that had actuals, zeros included: the grid save
removes a cell whose amount is 0, so copying again leaves no cell of an earlier copy behind."""

from collections import defaultdict
from collections.abc import Iterable, Sequence
from decimal import Decimal
from typing import TypedDict

from api.accounts.bas_data.result_accounts import is_arets_resultat_account
from api.money import Number, round_ore, to_double
from api.reports.budget_months import calendar_month_of
from api.reports.budget_spread import MonthAmount, profile_from_actuals

_ZERO = Decimal(0)


class AccountMonthAmount(TypedDict):
  account_number: str
  month: str
  """'YYYY-MM'"""
  amount: Decimal


def copy_actuals_to_months(actuals: Iterable[AccountMonthAmount], budget_months: Sequence[str], percent_change: Number = 0) -> list[AccountMonthAmount]:
  """copyActualsToMonths: `percent_change` scales every month, in the doubles the TS used, rounded to öre."""
  factor = 1 + to_double(percent_change) / 100
  by_account: dict[str, list[MonthAmount]] = defaultdict(list)
  for actual in actuals:
    # Årets resultat (8990-8999) is the omföring of last year's result to equity, not a result to plan for: budgeting it would
    # cancel the budgeted result.
    if not is_arets_resultat_account(actual["account_number"]):
      by_account[actual["account_number"]].append({"month": actual["month"], "amount": actual["amount"]})
  cells: list[AccountMonthAmount] = []
  for account in sorted(by_account):
    profile = profile_from_actuals(by_account[account])
    for month in budget_months:
      amount = round_ore(to_double(profile.get(calendar_month_of(month), _ZERO)) * factor)
      cells.append({"account_number": account, "month": month, "amount": amount or _ZERO})
  return cells
