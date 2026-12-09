"""A budget's amounts summed in the database (src/lib/budgets/sums.ts, and the get_budget_line_sums RPC of migration
20261031121400, python_service).

Stub (PLAN 4.10), needed by platform.tests.04 (tests/integrity/test_pg_budget_line_sums.py); reports.api.10 ports it
with src/lib/budgets.
"""

from datetime import date
from decimal import Decimal
from typing import Any, TypedDict
from uuid import UUID

from api.common.port_stub import PortStub


class BudgetLineSum(TypedDict):
  account_number: str
  month: date | None
  dim_code: str | None
  amount: Decimal


async def get_budget_line_sums(
  session: Any,
  company_id: UUID,
  budget_id: UUID,
  from_: date | None = None,
  to: date | None = None,
  dimensions: dict[str, str] | None = None,
  exact: bool = False,
  by_month: bool = True,
  group_dim: str | None = None,
) -> list[BudgetLineSum]:
  """Per account (and month, and code of `group_dim`): the sum of the company's budget lines in the window, filtered
  by containment of `dimensions` (or equality with `exact`). Nothing for a budget of another company."""
  raise PortStub("supabase/migrations/20261031121400_budget_line_sums.sql:get_budget_line_sums")
