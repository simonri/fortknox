"""get_account_budget_line_counts (migration 20261031121200, python_service): the company's budget-line count per
account, which the kontoplan's delete paths read apart from get_account_usage_counts.

Stub (PLAN 4.10), needed by platform.tests.05 (tests/integrity/test_pg_budgets.py); ledger ports it with the prune
route (src/app/api/bookkeeping/accounts/prune/route.ts).
"""

from typing import Any
from uuid import UUID

from api.common.port_stub import PortStub


async def get_account_budget_line_counts(session: Any, company_id: UUID) -> list[dict[str, Any]]:
  """Rows `{account_number, budget_line_count}`, one per account a budget line of the company uses."""
  raise PortStub("supabase/migrations/20261031121200_budgets_redate_and_dimension_retention.sql:get_account_budget_line_counts")
