"""One page of a company's salary runs, oldest first (port of src/lib/salary/list-runs.ts).

One implementation behind the v1 route GET /salary-runs and the MCP tool gnubok_list_salary_runs
(lib/operations/salary-run-structure.ts), so the filters, the order and the pagination cannot drift between the
doors. Each door shapes the rows itself: v1 answers them as they are (with `id`), the MCP tool renames `id` to
`salary_run_id`.

Keyset pagination on (created_at, id) ascending, the v1 default cursor. A cursor that no longer decodes starts from
the first page. Outcomes are the TS objects as dicts: `{ok: True, data: {runs, next_cursor}}` or
`{ok: False, code: 'UNKNOWN_ERROR', error}` with the raw database error.
"""

from typing import Annotated, Any

from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.shared_types import SalaryRunStatus
from api.common.zod import OMIT, ZCoerceInt, ZodModel, gte, lte
from api.public_v1 import service as public_v1
from api.salary.rows import attempt, json_rows

# src/lib/api/v1/pagination.ts DEFAULT_LIMIT.
DEFAULT_LIMIT = 50


class SalaryRunListFiltersSchema(ZodModel):
  """The filters both doors validate. Coerced because v1 reads them from the query string."""

  period_year: Annotated[ZCoerceInt, gte(2020), lte(2100), Field(description="Only runs for this payroll year (2020-2100).")] = OMIT
  status: Annotated[SalaryRunStatus, Field(description="Only runs in this status.")] = OMIT


SALARY_RUN_SUMMARY_COLUMNS = (
  "id, period_year, period_month, payment_date, deviation_period_start, deviation_period_end, status, voucher_series, total_gross, total_tax, "
  + "total_net, total_avgifter, total_employer_cost, agi_generated_at, agi_submitted_at, approved_at, paid_at, booked_at, created_at"
)


async def list_salary_runs(
  session: AsyncSession,
  company_id: Any,
  *,
  period_year: int | None = None,
  period_month: int | None = None,
  status: SalaryRunStatus | None = None,
  cursor: str | None = None,
  limit: int | None = None,
) -> dict[str, Any]:
  """`limit` is the page size; the doors bound it to 1-100. Defaults to 50."""
  limit = DEFAULT_LIMIT if limit is None else limit
  decoded = public_v1.decode_default_cursor(cursor)

  where = "company_id = :c"
  params: dict[str, Any] = {"c": company_id, "n": limit + 1}
  if period_year is not None:
    where += " AND period_year = :y"
    params["y"] = period_year
  if period_month is not None:
    where += " AND period_month = :m"
    params["m"] = period_month
  if status:
    where += " AND status = :s"
    params["s"] = status
  if decoded is not None:
    # `.or(created_at.gt.<ts>,and(created_at.eq.<ts>,id.gt.<id>))`: strictly after the cursor row.
    ts = "CAST(CAST(:cursor_ts AS text) AS timestamptz)"
    where += f" AND (created_at > {ts} OR (created_at = {ts} AND id > CAST(CAST(:cursor_id AS text) AS uuid)))"
    params["cursor_ts"] = decoded["ts"]
    params["cursor_id"] = decoded["id"]

  result = await attempt(session, f"SELECT {SALARY_RUN_SUMMARY_COLUMNS} FROM salary_runs WHERE {where} ORDER BY created_at ASC, id ASC LIMIT :n", params)
  if result.error is not None:
    return {"ok": False, "code": "UNKNOWN_ERROR", "error": result.error}

  rows = json_rows(result)
  runs = rows[:limit]
  last = runs[-1] if runs else None
  return {"ok": True, "data": {"runs": runs, "next_cursor": public_v1.encode_default_cursor(last) if len(rows) > limit and last is not None else None}}
