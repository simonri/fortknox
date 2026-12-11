"""The budget grid's save and the actuals it is compared with (src/lib/budgets/service.ts, and the
upsert_budget_lines, upsert_budget_lines_preview and get_account_month_actuals RPCs of migration 20261031121100,
python_service).

Stubs (PLAN 4.10), needed by platform.tests.05 (tests/integrity/test_pg_budgets.py); reports.api.10 ports them with
src/lib/budgets.
"""

from datetime import date
from decimal import Decimal
from typing import Any, TypedDict
from uuid import UUID

from api.common.port_stub import PortStub


class AccountMonthActual(TypedDict):
  account_number: str
  month: date
  amount: Decimal


async def upsert_budget_lines(session: Any, budget_id: UUID, lines: list[dict[str, Any]]) -> dict[str, Any]:
  """Save every cell or none: `{ok: true, inserted, updated, deleted, unchanged}` (an amount of 0 removes the cell), or
  `{ok: false, code, ...}` naming what is wrong. A caller who may not write the company is refused (42501)."""
  raise PortStub("supabase/migrations/20261031121100_budgets.sql:upsert_budget_lines")


async def upsert_budget_lines_preview(session: Any, budget_id: UUID, lines: list[dict[str, Any]]) -> dict[str, Any]:
  """upsert_budget_lines' answer without writing (the STABLE dry run)."""
  raise PortStub("supabase/migrations/20261031121100_budgets.sql:upsert_budget_lines_preview")


async def get_account_month_actuals(
  session: Any,
  company_id: UUID,
  fiscal_period_id: UUID,
  from_: date | None = None,
  to: date | None = None,
  dimensions: dict[str, str] | None = None,
) -> list[AccountMonthActual]:
  """Per resultatkonto and month of the year: debit minus credit of the posted lines (from the ledger summaries when
  the company has them, else from the lines), without the year-end chain, filtered by containment of `dimensions`."""
  raise PortStub("supabase/migrations/20261031121100_budgets.sql:get_account_month_actuals")
