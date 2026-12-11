"""redate_fiscal_period (python_service): move a räkenskapsår's dates, or answer whether it can move (dry run), with
the blockers that stop it; since migration 20261031121200 a budget month left outside the year is one of them.

Stub (PLAN 4.10), needed by platform.tests.05 (tests/integrity/test_pg_budgets.py); bookkeeping ports it with
src/lib/core/bookkeeping/fiscal-year-service.ts.
"""

from datetime import date
from typing import Any
from uuid import UUID

from api.common.port_stub import PortStub


async def redate_fiscal_period(
  session: Any,
  company_id: UUID,
  period_id: UUID,
  period_start: date | None,
  period_end: date | None,
  name: str | None = None,
  dry_run: bool = False,
  user_id: UUID | None = None,
) -> dict[str, Any]:
  """`{ok: true, changed, ...}`, or `{ok: false, code: 'FISCAL_PERIOD_DATES_BLOCKED', blockers: [{code, message_sv}]}`."""
  raise PortStub("supabase/migrations/20261031121200_budgets_redate_and_dimension_retention.sql:redate_fiscal_period")
