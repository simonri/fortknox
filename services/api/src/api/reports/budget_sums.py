"""A budget's amounts summed in the database (port of src/lib/budgets/sums.ts and of the get_budget_line_sums RPC): the budget
grid's summed view and the reports' Budget columns read sums, never the lines."""

from datetime import date
from decimal import Decimal
from typing import TypedDict
from uuid import UUID

from sqlalchemy import func, null, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.models.platform import BudgetLine
from api.reports.budget_months import first_day_of, month_of


class BudgetLineSum(TypedDict):
  account_number: str
  month: date | None
  dim_code: str | None
  amount: Decimal


class BudgetSum(TypedDict):
  account_number: str
  month: str | None
  """'YYYY-MM', or None when summed over the window."""
  dim_code: str | None
  """The code of the grouped dimension; None when not grouped, or untagged on it."""
  amount: Decimal
  """SIE sign: debit positive."""


async def get_budget_line_sums(
  session: AsyncSession,
  company_id: UUID | str,
  budget_id: UUID | str,
  from_: date | None = None,
  to: date | None = None,
  dimensions: dict[str, str] | None = None,
  exact: bool = False,
  by_month: bool = True,
  group_dim: str | None = None,
) -> list[BudgetLineSum]:
  """Per account (and month, and code of `group_dim`): the sum of the company's budget lines in the window, filtered
  by containment of `dimensions` (or equality with `exact`). Nothing for a budget of another company."""
  month = BudgetLine.month if by_month else null()
  code = BudgetLine.dimensions[group_dim].astext if group_dim is not None else null()
  keys = [BudgetLine.account_number, *([month] if by_month else []), *([code] if group_dim is not None else [])]
  total = func.sum(BudgetLine.amount)
  query = (
    select(BudgetLine.account_number, month.label("month"), code.label("dim_code"), total.label("amount"))
    .where(BudgetLine.company_id == UUID(str(company_id)), BudgetLine.budget_id == UUID(str(budget_id)))
    .group_by(*keys)
    .having(total != 0)
    .order_by(*keys)
  )
  if from_ is not None:
    query = query.where(BudgetLine.month >= from_)
  if to is not None:
    query = query.where(BudgetLine.month <= to)
  if dimensions is not None:
    query = query.where(BudgetLine.dimensions == dimensions if exact else BudgetLine.dimensions.contains(dimensions))
  rows = await session.execute(query)
  return [BudgetLineSum(account_number=r.account_number, month=r.month, dim_code=r.dim_code, amount=r.amount) for r in rows]


async def read_budget_sums(
  session: AsyncSession,
  company_id: UUID | str,
  budget_id: UUID | str,
  *,
  from_month: str | None = None,
  to_month: str | None = None,
  dimensions: dict[str, str] | None = None,
  exact: bool = False,
  by_month: bool = True,
  group_dim: str | None = None,
) -> list[BudgetSum]:
  """readBudgetSums: the sums with the window and the months as 'YYYY-MM' (both ends included)."""
  first, last = (date.fromisoformat(first_day_of(month)) if month else None for month in (from_month, to_month))
  rows = await get_budget_line_sums(session, company_id, budget_id, first, last, dimensions, exact, by_month, group_dim)
  return [
    BudgetSum(account_number=r["account_number"], month=month_of(r["month"].isoformat()) if r["month"] else None, dim_code=r["dim_code"], amount=r["amount"])
    for r in rows
  ]
