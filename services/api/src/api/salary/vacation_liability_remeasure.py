"""Remeasuring the semesterlöneskuld (src/lib/salary/vacation-liability-remeasure.ts, salary.api.13). A stub for the
salary run's journal preview (salary.delta.03); salary.api.13 replaces the body and keeps the signature."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def plan_vacation_liability_remeasure(session: AsyncSession, company_id: Any, as_of: str, *, in_flight_run_id: str | None = None) -> dict[str, Any]:
  """planVacationLiabilityRemeasure: `{"ok": True, "data": plan}` (the plan's `lines` are the vacation voucher's), or
  `{"ok": False, "code"}`: VALIDATION_ERROR when no fiscal period covers the date."""
  raise PortStub("src/lib/salary/vacation-liability-remeasure.ts:planVacationLiabilityRemeasure")
