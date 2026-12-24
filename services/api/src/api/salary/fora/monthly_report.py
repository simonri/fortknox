"""Fora's monthly report (src/lib/salary/fora/monthly-report.ts, part 2 of salary.api.11). Stub for GET /salary/fora."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from api.common.port_stub import PortStub


async def generate_fora_monthly_report(session: AsyncSession, *, company_id: Any, year: int, month: int) -> dict[str, Any]:
  """generateForaMonthlyReport: `{"ok": True, "data": ForaMonthlyReport}` with the TS's keys (year, month, filename, file,
  payrolls, total_pay_amount, salary_run_ids, warnings), or `{"ok": False, "code"}`: FORA_REPORT_INCOMPLETE with `issues`,
  COMPANY_NOT_FOUND, or DB_ERROR with the driver error under `cause`."""
  raise PortStub("src/lib/salary/fora/monthly-report.ts:generateForaMonthlyReport")
