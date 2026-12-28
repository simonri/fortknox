"""Spreading a yearly budget amount over the months of a budget year (port of src/lib/budgets/spread.ts).

Every month gets whole öre and the last month takes what is left, so the months add up to the yearly amount exactly. The products
with the months' weights and the last month's remainder are taken in doubles, as the TS did: round_ore lands on the TS's öre."""

import math
from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import NamedTuple, TypedDict

from api.money import round_ore, to_double
from api.reports.budget_months import calendar_month_of

_ZERO = Decimal(0)


class MonthAmount(TypedDict):
  month: str
  """'YYYY-MM'"""
  amount: Decimal


class ProfileSpread(NamedTuple):
  months: list[MonthAmount]
  fell_back_to_even: bool
  """The profile sums to zero over these months: it says nothing about the season."""


def _spread_by_weights(total: Decimal, months: Sequence[str], weights: Sequence[float]) -> list[MonthAmount]:
  """Weights that sum to 1 over `months`, the remainder last."""
  spread: list[MonthAmount] = []
  assigned = _ZERO
  for i, (month, weight) in enumerate(zip(months, weights, strict=True)):
    amount = round_ore(to_double(total) - to_double(assigned)) if i == len(months) - 1 else round_ore(to_double(total) * weight)
    assigned = round_ore(assigned + amount)
    # A revenue total (negative) times a zero share is -0: a month is 0.
    spread.append({"month": month, "amount": amount or _ZERO})
  return spread


def spread_evenly(total: Decimal, months: Sequence[str]) -> list[MonthAmount]:
  """spreadEvenly: the same amount every month, the remainder in the last."""
  return _spread_by_weights(total, months, [1 / len(months)] * len(months)) if months else []


def profile_from_actuals(actuals: Iterable[MonthAmount]) -> dict[str, Decimal]:
  """profileFromActuals: one account's booked amount per calendar month ('01'..'12'). A calendar month that occurs twice (an
  18-month year) keeps the later one, the most recent season."""
  return {calendar_month_of(a["month"]): a["amount"] for a in sorted(actuals, key=lambda a: a["month"])}


def spread_by_profile(total: Decimal, months: Sequence[str], profile: Mapping[str, Decimal]) -> ProfileSpread:
  """spreadByProfile: in proportion to the profile's amount in each month's calendar month."""
  if not months:
    return ProfileSpread([], False)
  raw = [to_double(profile.get(calendar_month_of(month), _ZERO)) for month in months]
  # A month that went against the year (a credit note month on a cost account) gets no share: weights stay between 0 and 1, so
  # a year whose months nearly cancel cannot blow one month up.
  year = _js_sum(raw)
  shares = [max(0.0, r * math.copysign(1, year) if year else 0.0) for r in raw]
  whole = _js_sum(shares)
  if round_ore(whole) == 0:
    return ProfileSpread(spread_evenly(total, months), True)
  return ProfileSpread(_spread_by_weights(total, months, [share / whole for share in shares]), False)


def _js_sum(values: Iterable[float]) -> float:
  """`reduce((a, b) => a + b, 0)`: plain additions, where Python's sum() compensates for the lost digits."""
  total = 0.0
  for value in values:
    total += value
  return total
