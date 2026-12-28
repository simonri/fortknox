"""Budget against actual per resultatkonto and month (port of src/lib/budgets/budget-vs-actual.ts).

Inputs keep the ledger's SIE sign (debit positive); the answer is in the resultatrapport's (revenue positive, a positive sum is
a profit). A positive deviation is a better result than budgeted, on every account. Every account with a budget or an actual in
the window is a row, so one that was budgeted but never booked shows its whole deviation."""

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from decimal import Decimal
from typing import Any

from api.money import round_ore, to_double

_ZERO = Decimal(0)


def figures(budget: Decimal, actual: Decimal) -> dict[str, Decimal | None]:
  """figures: budget, actual and deviation to the öre, and the deviation in percent of |budget|, None when nothing is budgeted."""
  b, a = round_ore(budget), round_ore(actual)
  deviation = round_ore(a - b)
  return {
    "budget": b,
    "actual": a,
    "deviation": deviation,
    "deviation_percent": round_ore(to_double(deviation) / abs(to_double(b)) * 100) if b else None,
  }


def comparison(budget: Decimal, actual: Decimal) -> dict[str, Decimal | None]:
  """A report row's BudgetComparison: the figures without the actual, which the row already shows."""
  compared = figures(budget, actual)
  del compared["actual"]
  return compared


def compute_budget_vs_actual(
  *, months: Sequence[str], budget: Iterable[Mapping[str, Any]], actual: Iterable[Mapping[str, Any]], account_names: Mapping[str, str]
) -> dict[str, Any]:
  """computeBudgetVsActual: rows are {account_number, month 'YYYY-MM', amount}; months outside the window are left out."""

  def by_cell(rows: Iterable[Mapping[str, Any]]) -> dict[tuple[str, str], Decimal]:
    cells: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    for row in rows:
      if row["month"] in months:
        cells[row["account_number"], row["month"]] -= row["amount"]
    return cells

  budgeted, booked = by_cell(budget), by_cell(actual)
  accounts = sorted({account for account, _ in (*budgeted, *booked)})

  def across(over: Sequence[str]) -> dict[str, Any]:
    cells = [(sum((budgeted.get((a, m), _ZERO) for a in over), _ZERO), sum((booked.get((a, m), _ZERO) for a in over), _ZERO)) for m in months]
    return {
      "months": [{"month": month, **figures(b, a)} for month, (b, a) in zip(months, cells, strict=True)],
      "total": figures(sum((b for b, _ in cells), _ZERO), sum((a for _, a in cells), _ZERO)),
    }

  return {
    "months": list(months),
    "rows": [{"account_number": account, "account_name": account_names.get(account), **across([account])} for account in accounts],
    "totals": across(accounts),
  }
