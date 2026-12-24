"""Reading the rows of a trial balance (api.reports.service.generate_trial_balance): {account_number, account_name,
account_class} with the opening, period and closing debit and credit."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from api.money import from_double, to_double

type TrialBalanceRow = Mapping[str, Any]

_ZERO = Decimal(0)


@dataclass(frozen=True)
class TrialBalancePair:
  """One year's two trial balances. The year-end closing entry (source_type 'year_end') zeroes every class 3-8 account
  into 2099, so a single one can never serve both statements: `full` (the closing entry included) carries the booked 2099
  and drives the balance sheet; `pre_closing` (exclude-final) still has the result accounts open and drives the income
  statement."""

  full: Sequence[TrialBalanceRow]
  pre_closing: Sequence[TrialBalanceRow]


def amount(row: TrialBalanceRow, key: str) -> Decimal:
  """The row's amount, 0 when it has none (`row.x || 0`)."""
  value = row.get(key)
  return from_double(to_double(value)) if value else _ZERO


def net(row: TrialBalanceRow, side: str) -> Decimal:
  """Debit less credit of the row's `opening`, `period` or `closing` side."""
  return amount(row, f"{side}_debit") - amount(row, f"{side}_credit")
