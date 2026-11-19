"""Salary-run lifecycle routes ported in the salary.api.01 fix round: approve (port of
src/app/api/salary/runs/[id]/approve/route.ts)."""

from datetime import UTC, datetime
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.responses import Response

from api.common.route_context import RouteContext, with_route_context
from api.events.bus import event_bus
from api.events.types import SalaryRunApproved, event
from api.salary.payment.bank_account import employee_bank_details_remark
from api.salary.payment.effective_net import effective_net_payout_double
from api.salary.router import router
from api.salary.rows import attempt, json_row, json_rows, update_returning
from api.salary.ytd import refresh_run_ytd


def _iso_now() -> str:
  now = datetime.now(UTC)
  return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


@router.post("/salary/runs/{run_id}/approve", summary="Approve a salary run in review", response_model=None)
@with_route_context("salary.run.approve", require_write=True)
async def approve_run(request: Request, ctx: RouteContext, run_id: str) -> Response:
  """review -> approved (the authorization, after the pre-approve validation). ?force=true passes the overridable
  "bank details missing or invalid" guard: the payment-file generators hard-block on their own."""
  force = request.query_params.get("force") == "true"

  run = await attempt(
    ctx.session,
    "SELECT * FROM salary_runs WHERE id = CAST(CAST(:id AS text) AS uuid) AND company_id = :c AND status = 'review'",
    {"id": run_id, "c": ctx.company_id},
  )
  if run.error is not None or len(run.rows) != 1:
    return JSONResponse({"error": "Lönekörningen måste vara i granskningsstatus"}, status_code=400)

  # The read's error is not checked in the TS either: a failed read validates an empty roster.
  employees = await attempt(
    ctx.session,
    "SELECT sre.*, (SELECT jsonb_build_object('first_name', e.first_name, 'last_name', e.last_name, 'clearing_number', e.clearing_number, "
    + "'bank_account_number', e.bank_account_number, 'email', e.email) FROM employees e WHERE e.id = sre.employee_id) AS employee "
    + "FROM salary_run_employees sre WHERE sre.salary_run_id = CAST(CAST(:id AS text) AS uuid) AND sre.company_id = :c "
    + "ORDER BY sre.created_at, sre.ctid",
    {"id": run_id, "c": ctx.company_id},
  )

  blocking_errors: list[str] = []
  bank_detail_errors: list[str] = []
  warnings: list[str] = []
  for sre in json_rows(employees) if employees.error is None else []:
    emp: dict[str, Any] | None = sre.get("employee")
    if not emp:
      continue
    name = f"{emp['first_name']} {emp['last_name']}"
    # Bank details only matter for an actual payout: a zero net produces no payment-file line.
    remark = employee_bank_details_remark(name, emp.get("clearing_number"), emp.get("bank_account_number")) if effective_net_payout_double(sre) > 0 else None
    if remark:
      bank_detail_errors.append(remark)
    if not sre.get("calculation_breakdown"):
      blocking_errors.append(f"{name}: Beräkning saknas, kör beräkning först")
    if not emp.get("email"):
      warnings.append(f"{name}: E-post saknas, lönebesked kan inte skickas")

  if blocking_errors:
    return JSONResponse(
      {
        "error": "Valideringsfel: korrigera innan godkännande",
        "details": blocking_errors,
        "warnings": warnings,
        "code": "SALARY_APPROVE_BLOCKED",
        "overridable": False,
      },
      status_code=400,
    )
  if bank_detail_errors and not force:
    return JSONResponse(
      {
        "error": "Bankuppgifter saknas eller är ogiltiga för en eller flera anställda",
        "details": bank_detail_errors,
        "warnings": warnings,
        "code": "SALARY_APPROVE_BANK_DETAILS_MISSING",
        "overridable": True,
      },
      status_code=400,
    )

  approve_warnings = [*bank_detail_errors, *warnings] if force else warnings
  updated = await update_returning(
    ctx.session,
    "salary_runs",
    {"status": "approved", "approved_by": str(ctx.user.id), "approved_at": _iso_now()},
    {"id": run_id, "company_id": ctx.company_id, "status": "review"},
  )
  if updated.error is not None or len(updated.rows) != 1:
    return JSONResponse({"error": "Kunde inte godkänna lönekörningen"}, status_code=500)

  # Approval is the first status lönebesked can be sent from: bring the payslip's Ackumulerat up to date. Non-fatal.
  ytd_refresh = await refresh_run_ytd(ctx.session, company_id=ctx.company_id, salary_run_id=run_id)
  if not ytd_refresh["ok"]:
    ctx.log.warning("YTD refresh failed after approval", salaryRunId=run_id, message=ytd_refresh["message"])

  await event_bus.emit(
    event(SalaryRunApproved(salary_run_id=run_id, approved_by=str(ctx.user.id), user_id=str(ctx.user.id), company_id=str(ctx.company_id))),
    session=ctx.session,
  )
  return JSONResponse({"data": json_row(updated.rows[0]), "warnings": approve_warnings})
